"""Latest hourly mark prices keyed by (exchange, symbol)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import NamedTuple

import polars as pl

from api.api_platform.infrastructure.price_snapshot import (
    SNAPSHOT_FILENAME,
    PricePoint,
    coerce_utc,
    read_price_snapshot,
)
from shared.market_data_schema import PRICES_HOURLY_PYARROW_SCHEMA, scan_dataset
from shared.position_pnl import basis_leg_pnl


_LOOKBACK_HOURS = 48


class _CacheEntry(NamedTuple):
    fragment_paths: frozenset[Path]
    prices: Mapping[tuple[str, str], PricePoint]


class LatestPricesReader:
    """Reads the most-recent price per ``(exchange_lower, symbol_upper)``."""

    def __init__(self, path: Path) -> None:
        # `path` is the dataset *root* directory (`dt=YYYY-MM-DD` subdirs).
        self._root = path
        self._cache: _CacheEntry | None = None
        self._lock = Lock()

    def latest(self) -> Mapping[tuple[str, str], PricePoint]:
        base = self._hourly_latest()
        overlay = self._snapshot_overlay()
        if not overlay:
            return base
        merged = dict(base)
        merged.update(overlay)
        return merged

    def _hourly_latest(self) -> Mapping[tuple[str, str], PricePoint]:
        if not self._root.exists():
            return {}
        cutoff = datetime.now(UTC) - timedelta(hours=_LOOKBACK_HOURS)
        relevant = _files_for_window(self._root, cutoff)
        if not relevant:  # pragma: no cover - empty-window guard
            return {}

        with self._lock:
            cached = self._cache
            if cached is not None and cached.fragment_paths == relevant:  # pragma: no cover - cache hit
                return cached.prices

        prices = self._read(relevant, cutoff)
        entry = _CacheEntry(relevant, prices)
        with self._lock:
            self._cache = entry
        return prices

    def _snapshot_overlay(self) -> Mapping[tuple[str, str], PricePoint]:
        """The daemon's 60s snapshot, or {} when stale/missing/malformed."""
        return read_price_snapshot(self._root.parent / SNAPSHOT_FILENAME)

    def _read(self, files: frozenset[Path], cutoff: datetime) -> Mapping[tuple[str, str], PricePoint]:
        df = (
            scan_dataset(files, PRICES_HOURLY_PYARROW_SCHEMA)
            .collect()
            .filter(pl.col("timestamp") >= cutoff)
            .sort("timestamp")
        )
        if df.is_empty():  # pragma: no cover - empty-dataframe guard after window filter
            return {}
        df = df.group_by(["symbol", "exchange"]).last()
        prices: dict[tuple[str, str], PricePoint] = {}
        for row in df.iter_rows(named=True):
            try:
                price = float(row["price"])
            except ValueError, TypeError:  # pragma: no cover - malformed price guard
                continue
            # Prefer the exchange-reported price time (real staleness signal);
            # fall back to our collection-cycle timestamp when the venue/source
            # didn't supply one (price_time null) or the fragment predates the
            # column (missing_columns="insert" fills it null).
            raw_price_time = row["price_time"]
            updated_at = coerce_utc(raw_price_time if raw_price_time is not None else row["timestamp"])
            key = (str(row["exchange"]).strip().lower(), str(row["symbol"]).strip().upper())
            prices[key] = PricePoint(price=price, updated_at=updated_at)
        return prices


def _files_for_window(root: Path, cutoff: datetime) -> frozenset[Path]:
    cutoff_date = cutoff.date()
    matched: set[Path] = set()
    for partition_dir in root.glob("dt=*"):
        try:
            part_date = datetime.fromisoformat(partition_dir.name[len("dt=") :]).date()
        except ValueError:  # pragma: no cover - skip malformed dt=... directory
            continue
        if part_date < cutoff_date:  # pragma: no cover - skip past-cutoff partition
            continue
        matched.update(partition_dir.glob("*.parquet"))
    return frozenset(matched)


def lookup_price(
    prices: Mapping[tuple[str, str], PricePoint],
    exchange: str,
    symbol: str,
) -> float | None:
    point = prices.get((exchange.strip().lower(), symbol.strip().upper()))
    return point.price if point is not None else None


def lookup_price_updated_at(
    prices: Mapping[tuple[str, str], PricePoint],
    exchange: str,
    symbol: str,
) -> datetime | None:
    point = prices.get((exchange.strip().lower(), symbol.strip().upper()))
    return point.updated_at if point is not None else None


def compute_unrealized_basis(
    *,
    long_leg_price: float | None,
    short_leg_price: float | None,
    long_quantity: float | None,
    short_quantity: float | None,
    long_current: float | None,
    short_current: float | None,
) -> float | None:
    """Mark-to-market basis PnL given current mid quotes."""
    if (
        long_leg_price is None
        or short_leg_price is None
        or long_quantity is None
        or short_quantity is None
        or long_current is None
        or short_current is None
    ):
        return None
    return basis_leg_pnl(entry=long_leg_price, current=long_current, qty=long_quantity, side="long") + basis_leg_pnl(
        entry=short_leg_price, current=short_current, qty=short_quantity, side="short"
    )
