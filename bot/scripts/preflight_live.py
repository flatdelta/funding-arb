"""Live pre-flight - run this before touching the live container.

Two gates, in order.

Read-only: nothing is ordered, cancelled, transferred or written. Exit code is 0 only when every
gate passes, so it composes into a deploy script.

Usage (host, emulating the bot's IPv4-only docker network):

    .venv/bin/python -m bot.scripts.preflight_live
    .venv/bin/python -m bot.scripts.preflight_live --config config.live.json
    .venv/bin/python -m bot.scripts.preflight_live --offline-only

    cd deployment && docker compose --env-file ../.env.live -p live \
        run --rm --no-deps bot \
        python -m bot.scripts.preflight_live --config /app/config.json

NOTE: do not `source .env.live` in a shell to run this by hand - the OKX passphrase contains `<`,
which the shell eats as a redirect and truncates the value (OKX then rejects with 50105).
`load_env_file()` reads the file raw and injects it into `os.environ` in-process.

Caveat when run on the host: kucoin bans IPv6 outright, bingx 100419-rejects non-whitelisted IPv6
egress, and binance/okx are IP-whitelisted to the host's IPv4 - while the host publishes an AAAA
record. The bot never meets this because its docker network is IPv4-only. `--force-ipv4` (default
on) pins AF_INET so a host run measures the same path the container would; pass `--no-force-ipv4` to
measure the raw host.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import socket
import sys
from pathlib import Path
from typing import Any

import aiohttp

from bot.application.settings import AppSettings
from bot.application.trading_mode import TradingMode
from bot.di.container import make_container
from bot.di.types import GatewayRegistry
from bot.infrastructure.config.loader import build_app_settings, load_config
from bot.infrastructure.config.reachability import (
    DEFAULT_TIMEOUT_SEC,
    VenueReachability,
    check_reachability,
)
from bot.infrastructure.config.validator import (
    MissingCredentialsError,
    validate_credentials,
)


# Repo root on the host, `/app` in the bot image - in both, this file sits at
# `<root>/bot/scripts/`, and `config.live.json` / `.env.live` sit at the root.
ROOT = Path(__file__).resolve().parents[2]


def load_env_file(path: Path) -> dict[str, str]:
    """Read a dotenv file raw - no shell, no quote stripping beyond the edges."""
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


def _pin_ipv4() -> None:
    """Force AF_INET for every connection this process opens."""
    connector_init = aiohttp.TCPConnector.__init__

    def ipv4_connector(self: aiohttp.TCPConnector, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("family", socket.AF_INET)
        connector_init(self, *args, **kwargs)

    aiohttp.TCPConnector.__init__ = ipv4_connector  # type: ignore[method-assign]

    getaddrinfo = socket.getaddrinfo

    def ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return getaddrinfo(host, port, socket.AF_INET, type, proto, flags)

    socket.getaddrinfo = ipv4_getaddrinfo  # type: ignore[assignment]


def run_offline_gate(settings: AppSettings, env: dict[str, str]) -> list[str]:
    """Return the missing env var names; empty list means the gate passed."""
    try:
        validate_credentials(settings, environ=env)
    except MissingCredentialsError as exc:
        return list(exc.missing)
    return []


async def run_network_gate(raw_config: dict, *, timeout_sec: float) -> list[VenueReachability]:
    container = make_container(raw_config)
    gateways: GatewayRegistry | None = None
    try:
        gateways = await container.get(GatewayRegistry)
        return await check_reachability(gateways, timeout_sec=timeout_sec)
    finally:
        for gateway in (gateways or {}).values():
            if hasattr(gateway, "close"):
                with contextlib.suppress(Exception):
                    await gateway.close()
        await container.close()


def _print_results(results: list[VenueReachability]) -> None:
    width = max((len(r.venue) for r in results), default=0)
    for r in sorted(results, key=lambda r: (r.ok, r.venue)):
        mark = "ok  " if r.ok else "FAIL"
        tail = r.detail if r.ok else (r.error or "")
        print(f"  {r.venue:<{width}}  {mark}  {tail}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(ROOT / "config.live.json"))
    parser.add_argument("--env-file", default=str(ROOT / ".env.live"))
    parser.add_argument("--offline-only", action="store_true", help="skip the network gate")
    parser.add_argument("--timeout-sec", type=float, default=DEFAULT_TIMEOUT_SEC)
    parser.add_argument(
        "--force-ipv4",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="pin AF_INET to match the bot's IPv4-only docker network (default: on)",
    )
    args = parser.parse_args()

    config_path, env_path = Path(args.config), Path(args.env_file)
    if not config_path.exists():
        print(f"config not found: {config_path}")
        return 1

    raw_config = load_config(config_path)
    settings = build_app_settings(raw_config)

    # `--env-file` is a host path; inside the bot container compose has already
    # loaded the same variables, so an absent file is not an error. An absent
    # *credential* is - and the offline gate names it.
    env = dict(os.environ)
    env_source = "process environment (no env file)"
    if env_path.exists():
        env.update(load_env_file(env_path))
        env_source = str(env_path)

    print(f"config    {config_path}")
    print(f"env       {env_source}")
    print(f"mode      {settings.trading_mode.value}")
    print(f"venues    {len(settings.trading_cex) + len(settings.trading_dex)} configured\n")

    print("offline gate - credentials present")
    missing = run_offline_gate(settings, env)
    if missing:
        print(f"  FAIL  missing from {env_source}: {missing}")
        return 1
    print("  ok    every required env var is set\n")

    if args.offline_only:
        print("network gate skipped (--offline-only)")
        return 0

    if settings.trading_mode is TradingMode.DRY_RUN:
        print("network gate skipped: dry-run builds simulated gateways, there is no path to prove")
        return 0

    # The gateway factories read os.environ, not our dict - the bot's own
    # construction path is the point of this gate, so feed it the same way
    # docker's env_file would.
    os.environ.update(env)
    if args.force_ipv4:
        _pin_ipv4()

    print(f"network gate - signed read-only fetch_balance per venue (timeout {args.timeout_sec:g}s)")
    results = await run_network_gate(raw_config, timeout_sec=args.timeout_sec)
    _print_results(results)

    failed = [r.venue for r in results if not r.ok]
    if failed:
        print(f"\nUNREACHABLE: {failed} - do not restart the bot until these answer.")
        return 1
    print(f"\nall {len(results)} venues reachable through the configured path.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
