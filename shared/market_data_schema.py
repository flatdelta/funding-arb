"""Single source of truth for the on-disk market-data schemas written by `data_daemon` and consumed by
`bot/`, `backtester/`, and `api/`.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

import pyarrow as pa


if TYPE_CHECKING:
    import polars as pl


# Column tuples (legacy CSV order; kept for migration script)

FUNDING_RATES_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "symbol",
    "exchange",
    "rate",
    "rate_8h",
    "interval_hours",
    "predicted_rate",
)

PRICES_HOURLY_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "symbol",
    "exchange",
    "price",
)

LIQUIDITY_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "symbol",
    "exchange",
    "oi_usd",
    "bid_ask_pct",
    "depth_usd",
    "best_bid",
    "best_ask",
    "depth_basis",
)


# PyArrow schemas (authoritative on-disk types)

FUNDING_RATES_PYARROW_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("timestamp", pa.timestamp("us", tz="UTC")),
        pa.field("symbol", pa.string()),
        pa.field("exchange", pa.string()),
        pa.field("rate", pa.float64()),
        pa.field("rate_8h", pa.float64()),
        pa.field("interval_hours", pa.float64()),  # mostly 1/4/8, but keep float for any fractional venues
        pa.field("predicted_rate", pa.float64()),  # nullable - many venues never expose it
    ]
)

PRICES_HOURLY_PYARROW_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("timestamp", pa.timestamp("us", tz="UTC")),
        pa.field("symbol", pa.string()),
        pa.field("exchange", pa.string()),
        pa.field("price", pa.float64()),
        # Exchange-reported time of the price sample (last-trade / ticker time),
        # distinct from `timestamp` (our collection-cycle time). Nullable - many
        # venues / native sources don't expose it.
        pa.field("price_time", pa.timestamp("us", tz="UTC")),
    ]
)

LIQUIDITY_PYARROW_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("timestamp", pa.timestamp("us", tz="UTC")),
        pa.field("symbol", pa.string()),
        pa.field("exchange", pa.string()),
        pa.field("oi_usd", pa.float64()),
        pa.field("bid_ask_pct", pa.float64()),
        pa.field("depth_usd", pa.float64()),
        pa.field("best_bid", pa.float64()),  # nullable - Aster sometimes omits
        pa.field("best_ask", pa.float64()),  # nullable
        pa.field("depth_basis", pa.string()),
    ]
)


# Depth semantics (the contract beyond the column types)


class DepthReading(Enum):
    """The three things a (depth_usd, depth_basis) pair can say."""

    # A positive number - measured, whatever the basis says. The number is
    # proof on its own, and history matters here: the dataset predates the
    # basis column by months, and those windows carry real depth with no basis
    # at all.
    MEASURED = "measured"
    # A zero with a basis: the book was read and holds nothing in the band. A
    # fact about the market - the depth gate refuses it - not a gap in ours.
    MEASURED_EMPTY = "measured_empty"
    UNMEASURED = "unmeasured"


def classify_depth(depth_usd: float, depth_basis: str | None) -> DepthReading:
    """The one reading of a depth pair - writer and readers agree here."""
    if depth_usd > 0:
        return DepthReading.MEASURED
    if depth_basis:
        return DepthReading.MEASURED_EMPTY
    return DepthReading.UNMEASURED


def depth_measured(depth_usd: float, depth_basis: str | None) -> bool:
    return depth_usd > 0 or bool(depth_basis)


# polars read-schema derivation


def polars_schema_from(schema: pa.Schema) -> dict[str, pl.DataType]:
    """Derive a polars read-schema from an authoritative pyarrow schema."""
    import polars as pl

    def to_polars(t: pa.DataType) -> pl.DataType:
        if pa.types.is_timestamp(t):
            return pl.Datetime(time_unit=t.unit, time_zone=t.tz)
        if pa.types.is_string(t):
            return pl.String()
        if pa.types.is_float64(t):
            return pl.Float64()
        raise NotImplementedError(  # pragma: no cover - guard for future schema type additions
            f"polars_schema_from: no mapping for pyarrow type {t!r}"
        )

    return {field.name: to_polars(field.type) for field in schema}


def scan_dataset(files: Iterable[str | Path], pyarrow_schema: pa.Schema) -> pl.LazyFrame:
    """the read-side entry point for the on-disk data contract."""
    import polars as pl

    return pl.scan_parquet(
        [str(f) for f in files],
        schema=polars_schema_from(pyarrow_schema),
        missing_columns="insert",
        extra_columns="ignore",
    )


# Partition enumeration (the dt=YYYY-MM-DD Hive layout)


def partition_files_since(root: Path, since: datetime) -> frozenset[Path]:
    """Parquet fragments whose Hive partition (``dt=YYYY-MM-DD``) could hold rows at or after ``since``
    - the date-pushdown file list shared by every windowed reader (bot sizing/volatility/liquidity,
    api funding, daemon funding-rate).
    """
    since_date = since.date()
    matched: set[Path] = set()
    for partition_dir in root.glob("dt=*"):
        try:
            part_date = datetime.fromisoformat(partition_dir.name[len("dt=") :]).date()
        except ValueError:  # pragma: no cover - skip malformed dt=... directory
            continue
        if part_date < since_date:
            continue
        matched.update(partition_dir.glob("*.parquet"))
    return frozenset(matched)


def all_partition_files(root: Path) -> list[Path]:
    """Every parquet fragment under ``root`` (recursive), sorted - for readers that load the whole
    dataset and diff/filter in-frame rather than pushing the window down to partitions (the bot rate
    repository's incremental cache and the backtester loaders).
    """
    return sorted(root.rglob("*.parquet"))


# Filename / directory constants

# Legacy CSV filenames - used by migration script and one-time upgrade paths.
# New code paths should reference the directory constants below.
FUNDING_RATES_FILENAME = "funding_rates.csv"
PRICES_HOURLY_FILENAME = "prices_hourly.csv"
LIQUIDITY_FILENAME = "liquidity.csv"

# Parquet dataset directory names (relative to the data_dir root). Each is
# treated as a Hive-partitioned dataset by DuckDB / polars / pyarrow.
FUNDING_RATES_DIRNAME = "funding_rates"
PRICES_HOURLY_DIRNAME = "prices_hourly"
LIQUIDITY_DIRNAME = "liquidity"


# Errors


class SchemaMismatchError(Exception):
    """Raised when on-disk data does not match the expected schema."""


def verify_headers(actual: Iterable[str] | None, expected: tuple[str, ...]) -> None:
    """Raise `SchemaMismatchError` if `actual` differs from `expected`."""
    if actual is None:
        raise SchemaMismatchError(f"csv has no header row, expected {expected}")
    actual_tuple = tuple(actual)
    if actual_tuple != expected:
        raise SchemaMismatchError(f"csv header mismatch: expected {expected}, got {actual_tuple}")
