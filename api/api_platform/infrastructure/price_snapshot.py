"""The daemon's 60 s price snapshot, read for any view that shows a mark."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from shared.json_contracts import latest_prices_from_payload


SNAPSHOT_FILENAME = "latest_prices.json"

# The 60s snapshot counts as fresh for this long; beyond it the daemon is down
# or wedged and the snapshot says nothing about the market.
_SNAPSHOT_FRESH_SEC = 300


class PricePoint(NamedTuple):
    """Latest price plus the daemon timestamp it was published at."""

    price: float
    updated_at: datetime


def read_price_snapshot(path: Path) -> Mapping[tuple[str, str], PricePoint]:
    """Prices by ``(exchange_lower, symbol_upper)``, or {} when the snapshot is stale, missing or
    malformed.
    """
    try:
        age = datetime.now(UTC).timestamp() - path.stat().st_mtime
    except OSError:
        return {}
    if age > _SNAPSHOT_FRESH_SEC:
        return {}
    try:
        payload = json.loads(path.read_text())
    except OSError, json.JSONDecodeError:
        return {}
    snapshot = latest_prices_from_payload(payload)
    if snapshot is None:
        return {}
    try:
        fallback_ts = datetime.fromisoformat(snapshot.ts)
    except ValueError:
        return {}
    out: dict[tuple[str, str], PricePoint] = {}
    for entry in snapshot.prices:
        if entry.price <= 0:
            continue
        updated = fallback_ts
        if entry.price_time is not None:
            try:
                updated = datetime.fromisoformat(entry.price_time)
            except ValueError:  # pragma: no cover - contract emits isoformat
                updated = fallback_ts
        key = (entry.exchange.strip().lower(), entry.symbol.strip().upper())
        out[key] = PricePoint(price=float(entry.price), updated_at=coerce_utc(updated))
    return out


def coerce_utc(value: object) -> datetime:
    """Polars hands back tz-aware datetimes for the parquet ``timestamp`` column; normalise to UTC and
    treat naive as UTC defensively.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value)).replace(
        tzinfo=UTC
    )  # pragma: no cover - defensive; polars yields datetime
