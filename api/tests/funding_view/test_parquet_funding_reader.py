"""ParquetFundingReader - unit + contract round-trip with data_daemon's writer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.api_platform.application.errors import DataUnavailableError
from api.funding_view.infrastructure.parquet_funding_reader import (
    FundingAggregate,
    ParquetFundingReader,
)
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


# read_aggregates_since


def test_aggregates_collapse_to_one_row_per_pair(tmp_path: Path) -> None:
    """Three records for one pair -> one aggregate with mean rate_8h + n=3."""
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    base = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=base + timedelta(hours=h * 8),
                symbol="BTCUSDT",
                exchange="binance",
                rate=0.0001 * (h + 1),
                rate_8h=0.0001 * (h + 1),
                interval_hours=8,
                predicted_rate=0.00012 if h == 2 else None,
            )
            for h in range(3)
        ]
    )
    reader = ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    out = reader.read_aggregates_since(base - timedelta(hours=1))

    assert len(out) == 1
    agg = out[0]
    assert isinstance(agg, FundingAggregate)
    assert agg.symbol == "BTCUSDT"
    assert agg.exchange == "binance"
    assert agg.samples == 3
    # Latest record sits at h=2 -> 16h after base.
    assert agg.timestamp == base + timedelta(hours=16)
    assert agg.rate_latest == pytest.approx(0.0003)
    assert agg.rate_8h_latest == pytest.approx(0.0003)
    assert agg.predicted_rate_latest == pytest.approx(0.00012)
    # Mean of 0.0001, 0.0002, 0.0003.
    assert agg.avg_rate_8h == pytest.approx(0.0002)


def test_aggregates_filter_stale_records(tmp_path: Path) -> None:
    """Records strictly older than ``since`` must not influence the aggregate."""
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    cutoff = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=cutoff - timedelta(hours=24),
                symbol="X",
                exchange="b",
                rate=999,
                rate_8h=999,
                interval_hours=8,
            ),
            FundingRateRecord(
                timestamp=cutoff + timedelta(hours=1),
                symbol="X",
                exchange="b",
                rate=0.0002,
                rate_8h=0.0002,
                interval_hours=8,
            ),
        ]
    )
    reader = ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    [agg] = reader.read_aggregates_since(cutoff)

    assert agg.samples == 1
    assert agg.rate_latest == pytest.approx(0.0002)
    assert agg.avg_rate_8h == pytest.approx(0.0002)


def test_aggregates_sorted_by_symbol_exchange(tmp_path: Path) -> None:
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    base = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=base,
                symbol=sym,
                exchange=ex,
                rate=0.0,
                rate_8h=0.0,
                interval_hours=8,
            )
            for sym, ex in [
                ("ETHUSDT", "okx"),
                ("BTCUSDT", "hyperliquid"),
                ("BTCUSDT", "binance"),
            ]
        ]
    )
    reader = ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    out = reader.read_aggregates_since(base - timedelta(hours=1))

    assert [(a.symbol, a.exchange) for a in out] == [
        ("BTCUSDT", "binance"),
        ("BTCUSDT", "hyperliquid"),
        ("ETHUSDT", "okx"),
    ]


def test_aggregates_predicted_rate_null_round_trips_to_none(tmp_path: Path) -> None:
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
                symbol="X",
                exchange="b",
                rate=0.0,
                rate_8h=0.0,
                interval_hours=8,
                predicted_rate=None,
            )
        ]
    )
    reader = ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    [agg] = reader.read_aggregates_since(datetime(2026, 5, 1, tzinfo=UTC))

    assert agg.predicted_rate_latest is None


def test_aggregates_missing_directory_raises_data_unavailable(tmp_path: Path) -> None:
    reader = ParquetFundingReader(tmp_path / "does_not_exist")
    with pytest.raises(DataUnavailableError, match="not found"):
        reader.read_aggregates_since(datetime(2026, 5, 1, tzinfo=UTC))


def test_aggregates_no_files_returns_empty(tmp_path: Path) -> None:
    """Empty dataset directory (no partitions yet) -> empty list, not an error."""
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    reader = ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    assert reader.read_aggregates_since(datetime(2026, 5, 1, tzinfo=UTC)) == []
