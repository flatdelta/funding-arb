"""GetFundingSnapshotInteractor - pure unit tests with a fake reader."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.infrastructure.parquet_funding_reader import ParquetFundingReader
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


_NOW = datetime(2026, 5, 5, 12, 0, tzinfo=UTC)


def _make_reader(tmp_path: Path, records: list[FundingRateRecord]) -> ParquetFundingReader:
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_funding_rates(records)
    return ParquetFundingReader(tmp_path / FUNDING_RATES_DIRNAME)


def test_snapshot_returns_latest_per_pair(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=24),
            symbol="X",
            exchange="b",
            rate=0.0001,
            rate_8h=0.0001,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=8),
            symbol="X",
            exchange="b",
            rate=0.0003,
            rate_8h=0.0003,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=16),
            symbol="X",
            exchange="b",
            rate=0.0002,
            rate_8h=0.0002,
            interval_hours=8,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    out = interactor.execute(now=_NOW)

    assert len(out) == 1
    assert out[0].rate == 0.0003
    assert out[0].samples_3d == 3


def test_avg_3d_apr_correctly_annualises_8h_rate(tmp_path: Path) -> None:
    """Nine 8h-records of rate_8h = 0.0001 -> annualised ~ 0.0001 * 3 * 365 = 0.1095."""
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=72 - i * 8),
            symbol="X",
            exchange="b",
            rate=0.0001,
            rate_8h=0.0001,
            interval_hours=8,
        )
        for i in range(9)
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    [view] = interactor.execute(now=_NOW)

    assert view.avg_3d_apr is not None
    assert view.avg_3d_apr == pytest.approx(0.0001 * 3.0 * 365.0)
    assert view.samples_3d == 9


def test_records_outside_window_are_excluded(tmp_path: Path) -> None:
    records = [
        # Stale: 120h ago
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=120),
            symbol="X",
            exchange="b",
            rate=999,
            rate_8h=999,
            interval_hours=8,
        ),
        # Fresh
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=8),
            symbol="X",
            exchange="b",
            rate=0.0002,
            rate_8h=0.0002,
            interval_hours=8,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    [view] = interactor.execute(now=_NOW)

    assert view.samples_3d == 1
    assert view.rate == 0.0002


def test_filter_by_symbol(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="BTC",
            exchange="b",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="ETH",
            exchange="b",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="SOL",
            exchange="b",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    out = interactor.execute(symbols=["BTC", "ETH"], now=_NOW)

    assert {v.symbol for v in out} == {"BTC", "ETH"}


def test_filter_by_exchange(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="X",
            exchange="binance",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="X",
            exchange="okx",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="X",
            exchange="hyperliquid",
            rate=0,
            rate_8h=0,
            interval_hours=1,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    out = interactor.execute(exchanges=["hyperliquid", "okx"], now=_NOW)

    assert {v.exchange for v in out} == {"okx", "hyperliquid"}


def test_filters_combine_as_intersection(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="BTC",
            exchange="binance",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="BTC",
            exchange="okx",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="ETH",
            exchange="binance",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    out = interactor.execute(symbols=["BTC"], exchanges=["okx"], now=_NOW)

    assert len(out) == 1
    assert out[0].symbol == "BTC"
    assert out[0].exchange == "okx"


def test_predicted_rate_propagates_when_present(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="X",
            exchange="b",
            rate=0,
            rate_8h=0,
            interval_hours=8,
            predicted_rate=0.00012,
        )
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    [view] = interactor.execute(now=_NOW)
    assert view.predicted_rate == 0.00012


def test_output_sorted_deterministically(tmp_path: Path) -> None:
    records = [
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="ETH",
            exchange="okx",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="BTC",
            exchange="hyperliquid",
            rate=0,
            rate_8h=0,
            interval_hours=1,
        ),
        FundingRateRecord(
            timestamp=_NOW - timedelta(hours=4),
            symbol="BTC",
            exchange="binance",
            rate=0,
            rate_8h=0,
            interval_hours=8,
        ),
    ]
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, records))
    out = interactor.execute(now=_NOW)

    assert [(v.symbol, v.exchange) for v in out] == [
        ("BTC", "binance"),
        ("BTC", "hyperliquid"),
        ("ETH", "okx"),
    ]


def test_empty_csv_returns_empty(tmp_path: Path) -> None:
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, []))
    assert interactor.execute(now=_NOW) == []


def test_current_id_returns_none_when_interactor_has_no_cache(tmp_path: Path) -> None:
    """Defensive path: an interactor wired without a SnapshotCache (test-only setup) must surface
    ``None`` from ``current_id`` so the route can skip ETag emission rather than emit a meaningless
    one.
    """
    interactor = GetFundingSnapshotInteractor(_make_reader(tmp_path, []), cache=None)
    assert interactor.current_id() is None
