"""Latest liquidity snapshot keyed by (exchange, symbol) - the stale-leg signal."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import NamedTuple

import polars as pl

from shared.market_data_schema import (
    LIQUIDITY_PYARROW_SCHEMA,
    DepthReading,
    classify_depth,
    scan_dataset,
)


_LOOKBACK_HOURS = 48

# Display heuristic only - nothing trades on it.
WIDE_SPREAD_DISPLAY_PCT = 2.0


class LiquidityPoint(NamedTuple):
    """Latest book facts for one (exchange, symbol) leg."""

    depth_usd: float
    bid_ask_pct: float | None
    depth_basis: str | None
    updated_at: datetime


class _CacheEntry(NamedTuple):
    fragment_paths: frozenset[Path]
    points: Mapping[tuple[str, str], LiquidityPoint]


class LatestLiquidityReader:
    """Most-recent liquidity row per ``(exchange_lower, symbol_upper)``."""

    def __init__(self, path: Path) -> None:
        # `path` is the dataset root directory (`dt=YYYY-MM-DD` subdirs).
        self._root = path
        self._cache: _CacheEntry | None = None
        self._lock = Lock()

    def latest(self) -> Mapping[tuple[str, str], LiquidityPoint]:
        if not self._root.exists():
            return {}
        cutoff = datetime.now(UTC) - timedelta(hours=_LOOKBACK_HOURS)
        relevant = _files_for_window(self._root, cutoff)
        if not relevant:  # pragma: no cover - empty-window guard
            return {}

        with self._lock:
            cached = self._cache
            if cached is not None and cached.fragment_paths == relevant:  # pragma: no cover - cache hit
                return cached.points

        points = self._read(relevant, cutoff)
        entry = _CacheEntry(relevant, points)
        with self._lock:
            self._cache = entry
        return points

    def _read(self, files: frozenset[Path], cutoff: datetime) -> Mapping[tuple[str, str], LiquidityPoint]:
        df = (
            scan_dataset(files, LIQUIDITY_PYARROW_SCHEMA)
            .collect()
            .filter(pl.col("timestamp") >= cutoff)
            .sort("timestamp")
        )
        if df.is_empty():  # pragma: no cover - empty-dataframe guard after window filter
            return {}
        df = df.group_by(["symbol", "exchange"]).last()
        points: dict[tuple[str, str], LiquidityPoint] = {}
        for row in df.iter_rows(named=True):
            key = (str(row["exchange"]).strip().lower(), str(row["symbol"]).strip().upper())
            spread = row["bid_ask_pct"]
            basis = row["depth_basis"]
            points[key] = LiquidityPoint(
                depth_usd=float(row["depth_usd"] or 0.0),
                bid_ask_pct=None if spread is None else float(spread),
                depth_basis=None if basis is None else str(basis),
                updated_at=_coerce_utc(row["timestamp"]),
            )
        return points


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


def _coerce_utc(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value)).replace(
        tzinfo=UTC
    )  # pragma: no cover - defensive; polars yields datetime


def lookup_liquidity(
    points: Mapping[tuple[str, str], LiquidityPoint],
    exchange: str,
    symbol: str,
) -> LiquidityPoint | None:
    return points.get((exchange.strip().lower(), symbol.strip().upper()))


def mark_suspect(point: LiquidityPoint | None) -> tuple[bool | None, str | None]:
    """(suspect, reason) for one leg's mark price."""
    if point is None:
        return None, None
    reading = classify_depth(point.depth_usd, point.depth_basis)
    if reading is DepthReading.MEASURED_EMPTY:
        return True, "empty_book"
    if reading is DepthReading.UNMEASURED:
        return None, None
    if point.bid_ask_pct is not None and point.bid_ask_pct >= WIDE_SPREAD_DISPLAY_PCT:
        return True, "wide_spread"
    return False, None
