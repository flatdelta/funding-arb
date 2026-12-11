"""Entry point: ``python -m guardian [once|run|healthcheck|replay]``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import click
import structlog

from guardian.application.settings import GuardianSettings
from guardian.infrastructure.logging import configure_logging


_log = structlog.get_logger("guardian")
_HEARTBEAT = Path("logs/.guardian_heartbeat")
_SIGHT_OK = Path("logs/.guardian_sight_ok")


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(_now().timestamp()))


def _stamp_quietly(path: Path) -> None:
    with contextlib.suppress(OSError):
        _stamp(path)


def _load_env_file(path: str) -> None:
    """Parse KEY=VALUE lines into os.environ. Never sourced by a shell: the OKX passphrase contains
    ``<``.
    """
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        line = line.removeprefix("export ")
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _merge_bot_config(settings: GuardianSettings) -> GuardianSettings:
    if not settings.bot_config_path:
        return settings
    path = Path(settings.bot_config_path)
    if not path.exists():
        _log.warning("guardian_bot_config_missing", path=str(path))
        return settings
    return settings.with_bot_venues(json.loads(path.read_text()))


class _NoHalt:
    """Read-only probe: never touch the bot's halt file."""

    def ensure(self, reason: str) -> bool:
        return False

    def release(self) -> bool:
        return False

    def owned(self) -> bool:
        return False


async def _close_all(closers: list[object]) -> None:
    for c in closers:
        close = getattr(c, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                await close()


def _build(settings: GuardianSettings, *, halt: bool, notify: bool):  # type: ignore[no-untyped-def]  # pragma: no cover - live wiring
    from guardian.application.guardian import ExposureGuardian
    from guardian.infrastructure.book_sql import SqlBookReader, build_engine
    from guardian.infrastructure.flattener import GatewayFlattener
    from guardian.infrastructure.halt_file import GuardianHaltFile
    from guardian.infrastructure.live_builder import build_gateways
    from guardian.infrastructure.notifier import LogNotifier, build_notifier
    from guardian.infrastructure.venues import GatewayPositionSource

    settings = _merge_bot_config(settings)
    gateways, closers = build_gateways(settings)
    db_url = os.environ.get("GUARDIAN_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
    reader = SqlBookReader(build_engine(db_url)) if db_url else None
    if reader is not None:
        closers.append(reader)
    else:
        _log.warning("guardian_no_database_url")
    notifier = (
        build_notifier(
            bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""), chat_id=os.environ.get("TELEGRAM_CHAT_ID", "")
        )
        if notify
        else LogNotifier()
    )
    closers.append(notifier)

    class _NoBook:
        async def open_legs(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("no GUARDIAN_DATABASE_URL configured")

        async def open_leg_fills(self, *, since):  # type: ignore[no-untyped-def]
            return ()

    guardian = ExposureGuardian(
        settings=settings,
        source=GatewayPositionSource(gateways),
        book=reader if reader is not None else _NoBook(),
        notifier=notifier,
        halt=GuardianHaltFile(settings.halt_file_path) if halt else _NoHalt(),
        clock=_now,
        flattener=GatewayFlattener(gateways) if settings.flatten_enabled else None,
    )
    return guardian, closers


def _print_report(report) -> None:  # type: ignore[no-untyped-def]
    for read in report.reads:
        state = "ok" if read.ok else f"UNREADABLE ({read.error})"
        click.echo(f"{read.venue:<12} {state}")
        for leg in read.legs:
            click.echo(f"    {leg.symbol:<14} {leg.qty:>20f}  px={leg.price}")
    click.echo(
        f"book: {'ok' if report.book.ok else f'UNAVAILABLE ({report.book.error})'}, {len(report.book.legs)} open legs"
    )
    for leg in report.book.legs:
        click.echo(f"    {leg.symbol:<14} {leg.qty:>20f}  {leg.venue}  {leg.position_id[:8]}")
    if not report.findings:
        click.echo("findings: none")
    for f in report.findings:
        click.echo(f"FINDING {f.kind.value:<16} {f.venue or '-':<12} {f.symbol or '-':<14} {f.detail}")
    for err in report.errors:
        click.echo(f"error: {err}")
    click.echo(f"halted: {report.halted}")


@click.group()
@click.option("--config", "-c", default="config_guardian.json", type=click.Path())
@click.option("--debug", is_flag=True)
@click.pass_context
def cli(ctx: click.Context, config: str, debug: bool) -> None:
    """Independent exposure guardian."""
    configure_logging(debug=debug)
    settings = GuardianSettings.from_json(config) if Path(config).exists() else GuardianSettings()
    _load_env_file(f".env.{settings.mode}")
    ctx.ensure_object(dict)
    ctx.obj["settings"] = settings


@cli.command()
@click.option("--no-halt", is_flag=True, help="read-only: never write or release the halt file")
@click.option("--no-telegram", is_flag=True, help="log notifications instead of sending them")
@click.pass_context
def once(ctx: click.Context, no_halt: bool, no_telegram: bool) -> None:  # pragma: no cover - live wiring
    """One poll against the live venues; print what was found."""
    settings: GuardianSettings = ctx.obj["settings"]
    if settings.flatten_enabled:
        settings = replace(settings, flatten_enabled=False)
        click.echo("flatten_enabled ignored for `once`; use `run` to arm it")

    async def _go() -> None:
        guardian, closers = _build(settings, halt=not no_halt, notify=not no_telegram)
        try:
            report = await guardian.poll()
        finally:
            await _close_all(closers)
        _print_report(report)
        if report.exposure:
            raise SystemExit(2)

    asyncio.run(_go())


@cli.command()
@click.pass_context
def run(ctx: click.Context) -> None:  # pragma: no cover - live loop
    """Poll forever every poll_interval_sec; heartbeat + sight markers for the healthcheck."""
    settings: GuardianSettings = ctx.obj["settings"]
    _log.info(
        "guardian_start",
        venues=list(settings.venues),
        poll_interval_sec=settings.poll_interval_sec,
        flatten_enabled=settings.flatten_enabled,
        halt_file=settings.halt_file_path,
    )

    async def _loop() -> None:
        guardian, closers = _build(settings, halt=True, notify=True)
        try:
            while True:
                try:
                    report = await guardian.poll()
                except Exception:
                    _log.exception("guardian_poll_failed")
                else:
                    if report.all_venues_read:
                        _stamp_quietly(_SIGHT_OK)
                _stamp(_HEARTBEAT)
                await asyncio.sleep(settings.poll_interval_sec)
        finally:
            await _close_all(closers)

    asyncio.run(_loop())


@cli.command()
@click.option("--max-age-sec", default=300, type=int, help="heartbeat older than this = dead loop")
@click.option("--max-sight-age-sec", default=900, type=int, help="no full-sight poll within this = blind (0 = off)")
def healthcheck(max_age_sec: int, max_sight_age_sec: int) -> None:
    """Liveness and sight: the loop ticks, and it has recently seen every venue."""
    if not _HEARTBEAT.exists():
        raise SystemExit("no guardian heartbeat")
    age = _now().timestamp() - float(_HEARTBEAT.read_text())
    if age > max_age_sec:
        raise SystemExit(f"stale guardian heartbeat ({age:.0f}s)")
    if max_sight_age_sec > 0:
        if not _SIGHT_OK.exists():
            raise SystemExit("guardian has never seen every venue")
        sight_age = _now().timestamp() - float(_SIGHT_OK.read_text())
        if sight_age > max_sight_age_sec:
            raise SystemExit(f"blind: last full-sight poll {sight_age:.0f}s ago")
    click.echo("ok")


@cli.command()
@click.argument("fixtures", nargs=-1, type=click.Path(exists=True))
@click.pass_context
def replay(ctx: click.Context, fixtures: tuple[str, ...]) -> None:
    """Run recorded snapshots through the diff; exit 1 if an expected finding is missing."""
    from datetime import timedelta

    from guardian.application.replay import load_fixture, missing_expectations
    from guardian.application.replay import replay as run_replay
    from guardian.domain.exposure import Tolerance

    settings: GuardianSettings = ctx.obj["settings"]
    tolerance = Tolerance(rel=settings.qty_rel_tolerance, abs_usd=settings.abs_usd_tolerance)
    failed = False
    for path in fixtures:
        fixture = load_fixture(path)
        findings = run_replay(
            fixture,
            tolerance=tolerance,
            churn_window=timedelta(minutes=settings.churn_window_min),
            churn_threshold=settings.churn_threshold,
        )
        missing = missing_expectations(fixture, findings)
        click.echo(f"== {fixture.name} ({fixture.now.isoformat()})")
        if fixture.note:
            click.echo(f"   {fixture.note}")
        for f in findings:
            click.echo(f"   {f.kind.value:<16} {f.venue or '-':<12} {f.symbol or '-':<14} {f.detail}")
        if missing:
            failed = True
            click.echo(f"   MISSING expected findings: {missing}")
        else:
            click.echo(f"   expected {len(fixture.expect)} finding(s): all raised")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":  # pragma: no cover
    cli()
