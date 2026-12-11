"""Contract tests for ``shared.market_data_schema.scan_dataset``."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from shared.market_data_schema import FUNDING_RATES_PYARROW_SCHEMA, polars_schema_from, scan_dataset


_TS = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)


def _write(tmp_path: Path, table: pa.Table, name: str = "frag.parquet") -> Path:
    p = tmp_path / name
    pq.write_table(table, p)
    return p


def test_reads_full_schema_with_declared_dtypes(tmp_path: Path) -> None:
    table = pa.table(
        {
            "timestamp": pa.array([_TS], pa.timestamp("us", tz="UTC")),
            "symbol": ["BTCUSDT"],
            "exchange": ["binance"],
            "rate": [0.0001],
            "rate_8h": [0.0008],
            "interval_hours": [1.0],
            "predicted_rate": pa.array([None], pa.float64()),
        },
        schema=FUNDING_RATES_PYARROW_SCHEMA,
    )
    df = scan_dataset([_write(tmp_path, table)], FUNDING_RATES_PYARROW_SCHEMA).collect()
    assert df.columns == list(FUNDING_RATES_PYARROW_SCHEMA.names)
    assert df.schema == polars_schema_from(FUNDING_RATES_PYARROW_SCHEMA)
    assert df["rate"][0] == 0.0001


def test_missing_nullable_column_is_inserted_as_null(tmp_path: Path) -> None:
    # A fragment written before `predicted_rate` existed - six columns only.
    partial = pa.schema([f for f in FUNDING_RATES_PYARROW_SCHEMA if f.name != "predicted_rate"])
    table = pa.table(
        {
            "timestamp": pa.array([_TS], pa.timestamp("us", tz="UTC")),
            "symbol": ["ETHUSDT"],
            "exchange": ["okx"],
            "rate": [0.0002],
            "rate_8h": [0.0016],
            "interval_hours": [8.0],
        },
        schema=partial,
    )
    df = scan_dataset([_write(tmp_path, table)], FUNDING_RATES_PYARROW_SCHEMA).collect()
    assert "predicted_rate" in df.columns
    assert df["predicted_rate"][0] is None


def test_extra_column_is_ignored(tmp_path: Path) -> None:
    extended = FUNDING_RATES_PYARROW_SCHEMA.append(pa.field("future_col", pa.float64()))
    table = pa.table(
        {
            "timestamp": pa.array([_TS], pa.timestamp("us", tz="UTC")),
            "symbol": ["SOLUSDT"],
            "exchange": ["bybit"],
            "rate": [0.0003],
            "rate_8h": [0.0024],
            "interval_hours": [1.0],
            "predicted_rate": pa.array([0.0003], pa.float64()),
            "future_col": [42.0],
        },
        schema=extended,
    )
    df = scan_dataset([_write(tmp_path, table)], FUNDING_RATES_PYARROW_SCHEMA).collect()
    assert "future_col" not in df.columns
    assert df.columns == list(FUNDING_RATES_PYARROW_SCHEMA.names)


def test_dtype_drift_fails_loudly_at_read(tmp_path: Path) -> None:
    drifted = pa.schema(
        [
            (f.name, pa.timestamp("ns", tz="UTC") if f.name == "timestamp" else f.type)
            for f in FUNDING_RATES_PYARROW_SCHEMA
        ]
    )
    table = pa.table(
        {
            "timestamp": pa.array([_TS], pa.timestamp("ns", tz="UTC")),
            "symbol": ["XRPUSDT"],
            "exchange": ["binance"],
            "rate": [0.0001],
            "rate_8h": [0.0008],
            "interval_hours": [1.0],
            "predicted_rate": pa.array([None], pa.float64()),
        },
        schema=drifted,
    )
    with pytest.raises(pl.exceptions.SchemaError, match="timestamp"):
        scan_dataset([_write(tmp_path, table)], FUNDING_RATES_PYARROW_SCHEMA).collect()
