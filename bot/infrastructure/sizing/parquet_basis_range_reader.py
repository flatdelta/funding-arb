from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol
from shared.market_data_schema import PRICES_HOURLY_PYARROW_SCHEMA, partition_files_since, scan_dataset


log = structlog.get_logger()

_LOOKBACK_HOURS = 24


class ParquetBasisRangeReader:
    """Implements BasisRangeReader port over `prices_hourly` parquet."""

    def __init__(self, prices_path: str | Path) -> None:
        self._root = Path(prices_path)
        # (symbol_str, exchange_name) -> {hour_bucket_dt: price}
        self._cache: dict[tuple[str, str], dict[datetime, Decimal]] = {}
        self._seen_files: frozenset[Path] = frozenset()

    # Port method

    def basis_range_24h_pct(
        self,
        *,
        symbol: Symbol,
        long_exchange: Exchange,
        short_exchange: Exchange,
    ) -> Decimal | None:
        self._auto_refresh()

        long_key = (symbol.value, long_exchange.name)
        short_key = (symbol.value, short_exchange.name)
        long_buckets = self._cache.get(long_key)
        short_buckets = self._cache.get(short_key)
        if not long_buckets or not short_buckets:
            return None

        bases: list[Decimal] = []
        for bucket, l_px in long_buckets.items():
            s_px = short_buckets.get(bucket)
            if s_px is None or s_px <= 0:  # pragma: no cover - guard for missing/zero short price in bucket
                continue
            bases.append((l_px - s_px) / s_px * Decimal(100))

        if len(bases) < 2:  # pragma: no cover - <2 buckets after filter; partial-data guard
            return None
        return max(bases) - min(bases)

    # Refresh

    def _auto_refresh(self) -> None:
        if not self._root.exists():  # pragma: no cover - dataset-missing guard (503 path)
            return
        cutoff = datetime.now(UTC) - timedelta(hours=_LOOKBACK_HOURS)
        relevant_files = partition_files_since(self._root, cutoff)
        if relevant_files == self._seen_files:  # pragma: no cover - cache-hit shortcut
            return
        self._refresh(relevant_files, cutoff)

    def _refresh(self, files: frozenset[Path], cutoff: datetime) -> None:
        self._cache = {}
        if not files:  # pragma: no cover - empty-file-set early return
            self._seen_files = files
            return

        df = scan_dataset(files, PRICES_HOURLY_PYARROW_SCHEMA).collect().filter(pl.col("timestamp") >= cutoff)
        if df.is_empty():  # pragma: no cover - all-rows-out-of-window guard
            self._seen_files = files
            return

        # Bucket each row into its hour and group last-sample-wins by (symbol,
        # exchange, hour_bucket).
        df = df.with_columns(pl.col("timestamp").dt.truncate("1h").alias("bucket"))
        df = df.sort("timestamp").group_by(["symbol", "exchange", "bucket"]).last()

        for row in df.iter_rows(named=True):
            try:
                price = Decimal(str(row["price"]))
            except ValueError, ArithmeticError:  # pragma: no cover - guard malformed parquet price
                continue
            if price <= 0:  # pragma: no cover - guard zero/negative price
                continue
            self._cache.setdefault((row["symbol"], row["exchange"]), {})[row["bucket"]] = price

        self._seen_files = files
        log.debug(
            "parquet_basis_range_cache_refreshed",
            keys=len(self._cache),
            files=len(files),
            lookback_hours=_LOOKBACK_HOURS,
        )
