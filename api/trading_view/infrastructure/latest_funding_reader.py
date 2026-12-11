"""Latest funding interval per ``(exchange, symbol)`` keyed by lower/upper-cased pair."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import NamedTuple

import polars as pl

from shared.market_data_schema import FUNDING_RATES_PYARROW_SCHEMA, scan_dataset


_LOOKBACK_HOURS = 48


class _CacheEntry(NamedTuple):
    fragment_paths: frozenset[Path]
    intervals: Mapping[tuple[str, str], int]


class LatestFundingReader:
    """Reads the most-recent ``interval_hours`` per ``(exchange_lower, symbol_upper)``."""

    def __init__(self, path: Path) -> None:
        # `path` is the dataset *root* directory (`dt=YYYY-MM-DD` subdirs).
        self._root = path
        self._cache: _CacheEntry | None = None
        self._lock = Lock()

    def latest(self) -> Mapping[tuple[str, str], int]:
        if not self._root.exists():
            return {}
        cutoff = datetime.now(UTC) - timedelta(hours=_LOOKBACK_HOURS)
        relevant = _files_for_window(self._root, cutoff)
        if not relevant:  # pragma: no cover - empty-window guard
            return {}

        with self._lock:
            cached = self._cache
            if cached is not None and cached.fragment_paths == relevant:  # pragma: no cover - cache hit
                return cached.intervals

        intervals = self._read(relevant, cutoff)
        entry = _CacheEntry(relevant, intervals)
        with self._lock:
            self._cache = entry
        return intervals

    def _read(self, files: frozenset[Path], cutoff: datetime) -> Mapping[tuple[str, str], int]:
        df = (
            scan_dataset(files, FUNDING_RATES_PYARROW_SCHEMA)
            .collect()
            .filter(pl.col("timestamp") >= cutoff)
            .filter(pl.col("interval_hours").is_not_null())
            .sort("timestamp")
        )
        if df.is_empty():  # pragma: no cover - empty-dataframe guard after window filter
            return {}
        df = df.group_by(["symbol", "exchange"]).last()
        intervals: dict[tuple[str, str], int] = {}
        for row in df.iter_rows(named=True):
            try:
                hours = int(float(row["interval_hours"]))
            except ValueError, TypeError:  # pragma: no cover - malformed row guard
                continue
            if hours <= 0:  # pragma: no cover - non-positive interval guard
                continue
            key = (str(row["exchange"]).strip().lower(), str(row["symbol"]).strip().upper())
            intervals[key] = hours
        return intervals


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


def lookup_interval(
    intervals: Mapping[tuple[str, str], int],
    exchange: str,
    symbol: str,
) -> int | None:
    return intervals.get((exchange.strip().lower(), symbol.strip().upper()))


# next-funding-boundary helper


# Sanity bound - every exchange we trade has interval <= 8h. Anything past 24h
# is almost certainly a stale derivation artifact (we've seen 2000h in the
# wild) and would render as a useless "next funding in 83 days" in the UI.
_MAX_PLAUSIBLE_INTERVAL_HOURS = 24


def next_funding_at(interval_hours: int | None, now: datetime) -> datetime | None:
    """Return the next UTC funding boundary strictly after ``now``."""
    if interval_hours is None or interval_hours <= 0 or interval_hours > _MAX_PLAUSIBLE_INTERVAL_HOURS:
        return None
    aware = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    midnight = aware.replace(hour=0, minute=0, second=0, microsecond=0)
    hours_since_midnight = (aware - midnight).total_seconds() / 3600.0
    # `//` floor-divides; +1 always advances past the current boundary, whether
    # we're between boundaries or sitting exactly on one.
    ticks_passed = int(hours_since_midnight // interval_hours)
    return midnight + timedelta(hours=(ticks_passed + 1) * interval_hours)
