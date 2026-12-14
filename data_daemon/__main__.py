"""Entry point: ``python -m data_daemon [run|healthcheck|stats|coverage]``"""

from __future__ import annotations

import asyncio
import contextlib
import sys

import click
import structlog

from data_daemon.application.settings import DaemonSettings
from data_daemon.infrastructure.logging import configure_logging


@click.group(invoke_without_command=True)
@click.option(
    "--config",
    "-c",
    default="/app/config_daemon.json",
    type=click.Path(),
    help="Path to daemon config JSON.",
)
@click.option("--debug", is_flag=True, help="Enable debug logging.")
@click.pass_context
def cli(ctx: click.Context, config: str, debug: bool) -> None:
    """Funding rate data collection daemon."""
    configure_logging(debug=debug)
    ctx.ensure_object(dict)
    ctx.obj["config"] = config
    if ctx.invoked_subcommand is None:
        ctx.invoke(run)


@cli.command()
@click.pass_context
def run(ctx: click.Context) -> None:
    """Start the daemon (default command)."""
    settings = _load_settings(ctx.obj["config"])
    # uvloop is the de-facto faster asyncio implementation; sys_platform gate
    # matches pyproject (uvloop has no Windows wheel). Falling back to the
    # stdlib loop keeps local Windows runs working.
    loop_factory = None
    if sys.platform != "win32":
        try:
            import uvloop
        except ImportError:
            pass
        else:
            loop_factory = uvloop.new_event_loop
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_run_daemon(settings), loop_factory=loop_factory)


async def _run_daemon(settings: DaemonSettings) -> None:
    from data_daemon.application.daemon_service import DaemonService
    from data_daemon.di import create_production_container

    container = create_production_container(settings)
    async with container:
        daemon = await container.get(DaemonService)
        await daemon.run()


@cli.command()
@click.option("--file", default="/app/data_ccxt/daemon_heartbeat.json")
@click.option("--max-age-sec", default=300, type=int)
def healthcheck(file: str, max_age_sec: int) -> None:
    """Check daemon liveness via heartbeat file."""
    from data_daemon.healthcheck import check_health

    sys.exit(check_health(file, max_age_sec))


@cli.command()
@click.pass_context
def stats(ctx: click.Context) -> None:
    """Show collection statistics."""
    settings = _load_settings(ctx.obj["config"])

    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )

    writer = ParquetMarketDataWriter(settings.data_dir)
    result = writer.stats()
    for name, info in result.items():
        records = int(info.get("records", 0))
        size = info.get("size_mb", 0)
        click.echo(f"{name}: {records:,} records, {size:.1f} MB")


@cli.command()
@click.option("--hours", default=1.0, show_default=True, help="How far back to look.")
@click.pass_context
def coverage(ctx: click.Context, hours: float) -> None:
    """Show the markets collected per venue."""
    settings = _load_settings(ctx.obj["config"])

    from datetime import UTC, datetime, timedelta

    from data_daemon.application.queries import GetCoverageQuery
    from data_daemon.infrastructure.persistence.parquet_funding_rate_reader import ParquetFundingRateReader

    since = datetime.now(UTC) - timedelta(hours=hours)
    result = GetCoverageQuery(ParquetFundingRateReader(settings.funding_rates_path)).execute(since)
    if not result.markets_by_venue:
        click.echo(f"No funding samples in the last {hours:g} h. The first collection cycle takes a few minutes.")
        return
    click.echo(result.render())


def _load_settings(config_path: str) -> DaemonSettings:
    log = structlog.get_logger()
    try:
        return DaemonSettings.from_json(config_path)
    except Exception as exc:
        log.error("config_load_failed", path=config_path, error=str(exc))
        sys.exit(1)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
