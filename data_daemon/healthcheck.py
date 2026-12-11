"""Standalone liveness check invoked by Docker HEALTHCHECK."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import orjson


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")


def _out(msg: str) -> None:
    sys.stdout.write(msg + "\n")


def check_health(file: str, max_age_sec: int) -> int:
    """Return 0=healthy, 1=missing, 2=malformed, 3=stale."""
    path = Path(file)
    if not path.is_file():
        _err(f"UNHEALTHY: heartbeat file missing: {path}")
        return 1

    try:
        hb = orjson.loads(path.read_bytes())
        ts = datetime.fromisoformat(hb["ts"])
    except Exception as exc:
        _err(f"UNHEALTHY: bad heartbeat file: {exc}")
        return 2

    age = (datetime.now(UTC) - ts).total_seconds()
    if age > max_age_sec:
        _err(f"UNHEALTHY: heartbeat stale by {age:.0f}s (max {max_age_sec}s)")
        return 3

    _out(f"OK: heartbeat {age:.0f}s old, tick={hb.get('tick')}")
    return 0


def main() -> int:  # pragma: no cover - CLI entry point invoked via Docker HEALTHCHECK
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="/app/data_ccxt/daemon_heartbeat.json")
    parser.add_argument("--max-age-sec", type=int, default=300)
    args = parser.parse_args()
    return check_health(args.file, args.max_age_sec)


if __name__ == "__main__":
    sys.exit(main())
