"""The depth_basis column: how a number that changed meaning three times in four days becomes tellable
apart.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from data_daemon.domain.models import LiquidityRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.market_data_schema import LIQUIDITY_PYARROW_SCHEMA, scan_dataset


_TS = datetime(2026, 8, 3, 12, tzinfo=UTC)


def _write(tmp_path: Path, records: list[LiquidityRecord]) -> Path:
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.append_liquidity(records)
    return tmp_path


class TestTheColumnRoundTrips:
    def test_a_tagged_row_reads_back_tagged(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path,
            [
                LiquidityRecord(
                    timestamp=_TS,
                    symbol="BTCUSDT",
                    exchange="okx",
                    oi_usd=1e6,
                    bid_ask_pct=0.01,
                    depth_usd=5e5,
                    depth_basis="book",
                )
            ],
        )
        files = list(root.rglob("*.parquet"))

        df = scan_dataset(files, LIQUIDITY_PYARROW_SCHEMA).collect()

        assert df["depth_basis"].to_list() == ["book"]

    def test_an_unmeasured_row_is_empty_not_null(self, tmp_path: Path) -> None:
        """Null is reserved for rows that predate the column; a row we wrote and simply measured
        nothing for says so explicitly.
        """
        root = _write(
            tmp_path,
            [
                LiquidityRecord(
                    timestamp=_TS,
                    symbol="ETHUSDT",
                    exchange="okx",
                    oi_usd=1e6,
                    bid_ask_pct=0.02,
                )
            ],
        )
        files = list(root.rglob("*.parquet"))

        df = scan_dataset(files, LIQUIDITY_PYARROW_SCHEMA).collect()

        assert df["depth_basis"].to_list() == [""]
        assert df["depth_basis"].null_count() == 0

    def test_a_pre_cutover_fragment_reads_back_null(self, tmp_path: Path) -> None:
        """History was written without the column; scan_dataset inserts it as null, which is exactly
        the marker readers filter on.
        """
        legacy = pl.DataFrame(
            {
                "timestamp": [_TS],
                "symbol": ["BTCUSDT"],
                "exchange": ["okx"],
                "oi_usd": [1e6],
                "bid_ask_pct": [0.01],
                "depth_usd": [87e9],  # the contract-unit defect era
                "best_bid": [60000.0],
                "best_ask": [60001.0],
            }
        )
        target = tmp_path / "dt=2026-07-01"
        target.mkdir(parents=True)
        legacy.write_parquet(target / "cycle_legacy.parquet")

        df = scan_dataset([target / "cycle_legacy.parquet"], LIQUIDITY_PYARROW_SCHEMA).collect()

        assert df["depth_basis"].null_count() == 1
