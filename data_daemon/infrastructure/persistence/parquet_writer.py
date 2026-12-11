"""Parquet market-data writer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from data_daemon.domain.models import (
    FundingRateRecord,
    LiquidityRecord,
    PriceRecord,
)
from data_daemon.domain.ports import MarketDataWriter
from shared.market_data_schema import (
    FUNDING_RATES_DIRNAME,
    FUNDING_RATES_PYARROW_SCHEMA,
    LIQUIDITY_DIRNAME,
    LIQUIDITY_PYARROW_SCHEMA,
    PRICES_HOURLY_DIRNAME,
    PRICES_HOURLY_PYARROW_SCHEMA,
)


log = structlog.get_logger()


class ParquetMarketDataWriter(MarketDataWriter):
    def __init__(self, data_dir: str) -> None:
        self._dir = Path(data_dir)
        self._funding_root = self._dir / FUNDING_RATES_DIRNAME
        self._prices_root = self._dir / PRICES_HOURLY_DIRNAME
        self._liquidity_root = self._dir / LIQUIDITY_DIRNAME

    def initialize(self) -> None:
        for root in (self._funding_root, self._prices_root, self._liquidity_root):
            root.mkdir(parents=True, exist_ok=True)
            log.info("parquet_table_ready", path=str(root))

    def append_funding_rates(self, records: list[FundingRateRecord]) -> int:
        if not records:
            return 0
        rows = [
            {
                "timestamp": r.timestamp,
                "symbol": r.symbol,
                "exchange": r.exchange,
                "rate": float(r.rate),
                "rate_8h": float(r.rate_8h),
                "interval_hours": float(r.interval_hours),
                "predicted_rate": (float(r.predicted_rate) if r.predicted_rate is not None else None),
            }
            for r in records
        ]
        return self._write(rows, FUNDING_RATES_PYARROW_SCHEMA, self._funding_root)

    def append_prices(self, records: list[PriceRecord]) -> int:
        if not records:  # pragma: no cover - empty-records fast path
            return 0
        rows = [
            {
                "timestamp": r.timestamp,
                "symbol": r.symbol,
                "exchange": r.exchange,
                "price": float(r.price),
                "price_time": r.price_time,
            }
            for r in records
        ]
        return self._write(rows, PRICES_HOURLY_PYARROW_SCHEMA, self._prices_root)

    def append_liquidity(self, records: list[LiquidityRecord]) -> int:
        if not records:  # pragma: no cover - empty-records fast path
            return 0
        rows = [
            {
                "timestamp": r.timestamp,
                "symbol": r.symbol,
                "exchange": r.exchange,
                "oi_usd": float(r.oi_usd),
                "bid_ask_pct": float(r.bid_ask_pct),
                "depth_usd": float(r.depth_usd),
                # 0 / None semantically equivalent on read; preserve None for
                # venues that omit BBO (Aster) instead of writing 0.
                "best_bid": (float(r.best_bid) if r.best_bid and r.best_bid > 0 else None),
                "best_ask": (float(r.best_ask) if r.best_ask and r.best_ask > 0 else None),
                # Written even when empty: null is reserved for rows that
                # predate the column, so history stays tellable apart from
                # "measured nothing".
                "depth_basis": r.depth_basis,
            }
            for r in records
        ]
        return self._write(rows, LIQUIDITY_PYARROW_SCHEMA, self._liquidity_root)

    def stats(self) -> dict[str, dict[str, float]]:
        result: dict[str, dict[str, float]] = {}
        for name, root in (
            ("funding_rates", self._funding_root),
            ("prices", self._prices_root),
            ("liquidity", self._liquidity_root),
        ):
            if not root.exists():  # pragma: no cover - dataset-not-yet-created guard
                result[name] = {"records": 0, "size_mb": 0}
                continue
            total_rows = 0
            total_bytes = 0
            for parquet_file in root.rglob("*.parquet"):
                total_bytes += parquet_file.stat().st_size
                # `metadata.num_rows` is read from the parquet footer without
                # scanning data - cheap.
                total_rows += pq.read_metadata(parquet_file).num_rows  # type: ignore[no-untyped-call]
            result[name] = {
                "records": float(total_rows),
                "size_mb": total_bytes / (1024 * 1024),
            }
        return result

    # Internal

    def _write(self, rows: list[dict], schema: pa.Schema, table_root: Path) -> int:
        """Write `rows` partitioned by record-timestamp date."""
        if not rows:  # pragma: no cover - empty-rows guard (caller already checks)
            return 0
        by_date: dict[str, list[dict]] = {}
        for row in rows:
            date_key = _date_key(row["timestamp"])
            by_date.setdefault(date_key, []).append(row)

        write_ts = _compact_timestamp(datetime.now(tz=UTC))
        total = 0
        for date_key, batch in by_date.items():
            partition_dir = table_root / f"dt={date_key}"
            partition_dir.mkdir(parents=True, exist_ok=True)
            target = partition_dir / f"cycle_{write_ts}.parquet"
            # If multiple batches in the same call hit the same partition (only
            # happens when two records share a date), the second write would
            # clobber the first because TS is identical. Guard with a counter
            # suffix.
            target = _unique_path(target)
            table = pa.Table.from_pylist(batch, schema=schema)
            pq.write_table(table, target, compression="zstd")  # type: ignore[no-untyped-call]
            total += len(batch)
            log.debug(
                "parquet_fragment_written",
                table=table_root.name,
                date=date_key,
                rows=len(batch),
                path=str(target),
            )
        return total


# Helpers


def _date_key(ts: datetime) -> str:
    """`YYYY-MM-DD` from a datetime, in UTC. Naive datetimes are treated as already-UTC (consistent
    with how data_daemon emits timestamps).
    """
    if ts.tzinfo is None:  # pragma: no cover - daemon writes aware ts; legacy guard
        return ts.date().isoformat()
    return ts.astimezone(UTC).date().isoformat()


def _compact_timestamp(now: datetime) -> str:
    """Compact ISO-8601 without separators, suitable for filenames."""
    return now.strftime("%Y%m%dT%H%M%SZ")


def _unique_path(target: Path) -> Path:
    """Append a numeric suffix if the target already exists."""
    if not target.exists():
        return target
    counter = 1
    while True:
        alt = target.with_stem(f"{target.stem}_{counter}")
        if not alt.exists():
            return alt
        counter += 1
