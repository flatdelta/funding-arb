"""Tests for ParquetBasisRangeReader - pre-entry 24h basis range lookup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.sizing.parquet_basis_range_reader import ParquetBasisRangeReader
from data_daemon.domain.models import PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import PRICES_HOURLY_DIRNAME


def _write_parquet(root: Path, records: list[PriceRecord]) -> Path:
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_prices(records)
    return root / PRICES_HOURLY_DIRNAME


def _hourly_ts(n: int, end: datetime | None = None) -> list[datetime]:
    end = end or datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return [end - timedelta(hours=n - 1 - i) for i in range(n)]


class TestParquetBasisRangeReader:
    def test_returns_none_when_dataset_missing(self, tmp_path: Path) -> None:
        reader = ParquetBasisRangeReader(tmp_path / "nonexistent")
        result = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert result is None

    def test_returns_none_when_only_one_leg_present(self, tmp_path: Path) -> None:
        ts = _hourly_ts(24)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="aster", price=100.0) for t in ts]
        prices_path = _write_parquet(tmp_path, records)
        reader = ParquetBasisRangeReader(prices_path)
        result = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert result is None

    def test_zero_basis_when_legs_match(self, tmp_path: Path) -> None:
        ts = _hourly_ts(24)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="aster", price=100.0) for t in ts] + [
            PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=100.0) for t in ts
        ]
        prices_path = _write_parquet(tmp_path, records)
        reader = ParquetBasisRangeReader(prices_path)
        result = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert result == Decimal(0)

    def test_computes_basis_range_correctly(self, tmp_path: Path) -> None:
        ts = _hourly_ts(24)
        records: list[PriceRecord] = []
        for i, t in enumerate(ts):
            records.append(PriceRecord(timestamp=t, symbol="XUSDT", exchange="aster", price=100.0))
            short_price = 99.0 + (i / 23.0) * 2.0  # 99..101
            records.append(PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=short_price))
        prices_path = _write_parquet(tmp_path, records)
        reader = ParquetBasisRangeReader(prices_path)
        result = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert result is not None
        assert Decimal("1.9") < result < Decimal("2.1"), f"got {result}"

    def test_picks_last_sample_per_hour(self, tmp_path: Path) -> None:
        """Multiple samples in same hour bucket -> keep last."""
        end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        records = [
            PriceRecord(timestamp=end, symbol="XUSDT", exchange="aster", price=100.0),
            PriceRecord(timestamp=end + timedelta(minutes=30), symbol="XUSDT", exchange="aster", price=150.0),
            PriceRecord(timestamp=end, symbol="XUSDT", exchange="binance", price=100.0),
            PriceRecord(timestamp=end + timedelta(minutes=30), symbol="XUSDT", exchange="binance", price=100.0),
            PriceRecord(timestamp=end - timedelta(hours=1), symbol="XUSDT", exchange="aster", price=100.0),
            PriceRecord(timestamp=end - timedelta(hours=1), symbol="XUSDT", exchange="binance", price=100.0),
        ]
        prices_path = _write_parquet(tmp_path, records)
        reader = ParquetBasisRangeReader(prices_path)
        result = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        # last sample for current hour bucket = 150 (long), 100 (short) -> basis
        # 50% prior hour = 0%; range = 50
        assert result is not None
        assert Decimal("49") < result < Decimal("51"), f"got {result}"

    def test_auto_refresh_on_new_fragment(self, tmp_path: Path) -> None:
        ts = _hourly_ts(24)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="aster", price=100.0) for t in ts] + [
            PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=100.0) for t in ts
        ]
        prices_path = _write_parquet(tmp_path, records)
        reader = ParquetBasisRangeReader(prices_path)
        first = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert first == Decimal(0)

        # Daemon writes another fragment with diverging short prices later in
        # the same hours - last-sample-per-bucket wins, so the new spread
        # becomes visible to the reader.
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        new_records = [
            PriceRecord(
                timestamp=t + timedelta(minutes=30),
                symbol="XUSDT",
                exchange="binance",
                price=99.0 + (i / 23.0) * 2.0,
            )
            for i, t in enumerate(ts)
        ]
        writer.append_prices(new_records)

        second = reader.basis_range_24h_pct(
            symbol=Symbol("XUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
        )
        assert second is not None
        assert second > Decimal("1.0")


@pytest.fixture(autouse=True)
def _isolate_tmp(tmp_path: Path) -> None:
    """No-op fixture kept for future symmetry with other test files."""
