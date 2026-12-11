"""LatestFundingReader + next_funding_at unit tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.trading_view.infrastructure.latest_funding_reader import (
    LatestFundingReader,
    lookup_interval,
    next_funding_at,
)
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


def _write(
    root: Path,
    rows: list[tuple[datetime, str, str, int]],
) -> None:
    """Write `rows` into the partitioned `funding_rates` parquet dataset."""
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=ts,
                symbol=symbol,
                exchange=exchange,
                rate=0.0001,
                rate_8h=0.0001,
                interval_hours=interval_hours,
            )
            for ts, symbol, exchange, interval_hours in rows
        ]
    )


# LatestFundingReader


def test_returns_empty_when_directory_missing(tmp_path: Path) -> None:
    reader = LatestFundingReader(tmp_path / "nope")
    assert reader.latest() == {}


def test_returns_latest_interval_per_exchange_symbol(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(
        tmp_path,
        [
            (base - timedelta(hours=2), "BTCUSDT", "binance", 8),
            (base - timedelta(hours=1), "BTCUSDT", "binance", 4),  # latest wins
            (base, "BTCUSDT", "binance", 4),
            (base, "BTCUSDT", "okx", 8),
            (base, "ETHUSDT", "binance", 1),
        ],
    )
    intervals = LatestFundingReader(tmp_path / FUNDING_RATES_DIRNAME).latest()

    assert intervals[("binance", "BTCUSDT")] == 4
    assert intervals[("okx", "BTCUSDT")] == 8
    assert intervals[("binance", "ETHUSDT")] == 1


def test_lookup_interval_normalises_inputs(tmp_path: Path) -> None:
    base = datetime.now(UTC)
    _write(tmp_path, [(base, "ETHUSDT", "binance", 8)])
    intervals = LatestFundingReader(tmp_path / FUNDING_RATES_DIRNAME).latest()
    assert lookup_interval(intervals, "BINANCE", "ethusdt") == 8
    assert lookup_interval(intervals, "okx", "ETHUSDT") is None


def test_cache_invalidates_when_new_fragment_appears(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 8)])
    reader = LatestFundingReader(tmp_path / FUNDING_RATES_DIRNAME)
    assert reader.latest()[("binance", "BTCUSDT")] == 8

    # Exchange flips to 4h funding; daemon writes a new fragment, the reader's
    # fragment-path cache key changes, fresh value surfaces.
    _write(tmp_path, [(base + timedelta(hours=1), "BTCUSDT", "binance", 4)])
    assert reader.latest()[("binance", "BTCUSDT")] == 4


# next_funding_at


def test_next_funding_at_8h_mid_window() -> None:
    now = datetime(2026, 5, 12, 10, 30, tzinfo=UTC)
    # Last 8h tick = 08:00; next tick = 16:00.
    assert next_funding_at(8, now) == datetime(2026, 5, 12, 16, 0, tzinfo=UTC)


def test_next_funding_at_4h_mid_window() -> None:
    now = datetime(2026, 5, 12, 10, 30, tzinfo=UTC)
    # Last 4h tick = 08:00; next = 12:00.
    assert next_funding_at(4, now) == datetime(2026, 5, 12, 12, 0, tzinfo=UTC)


def test_next_funding_at_1h_mid_window() -> None:
    now = datetime(2026, 5, 12, 10, 30, tzinfo=UTC)
    assert next_funding_at(1, now) == datetime(2026, 5, 12, 11, 0, tzinfo=UTC)


def test_next_funding_at_exactly_on_boundary_advances() -> None:
    """On an exact boundary the just-settled tick is gone - we return the *next* one, not "now"."""
    now = datetime(2026, 5, 12, 8, 0, 0, tzinfo=UTC)
    assert next_funding_at(8, now) == datetime(2026, 5, 12, 16, 0, tzinfo=UTC)


def test_next_funding_at_crosses_midnight() -> None:
    now = datetime(2026, 5, 12, 23, 30, tzinfo=UTC)
    # Last 8h tick = 16:00; next = next-day 00:00.
    assert next_funding_at(8, now) == datetime(2026, 5, 13, 0, 0, tzinfo=UTC)


def test_next_funding_at_naive_datetime_assumed_utc() -> None:
    """Defensive: a naive datetime is coerced to UTC rather than crashing."""
    now = datetime(2026, 5, 12, 10, 30)  # noqa: DTZ001 - intentionally testing naive-datetime coercion
    assert next_funding_at(8, now) == datetime(2026, 5, 12, 16, 0, tzinfo=UTC)


@pytest.mark.parametrize("bad_interval", [None, 0, -1])
def test_next_funding_at_returns_none_on_invalid_interval(bad_interval: int | None) -> None:
    assert next_funding_at(bad_interval, datetime.now(UTC)) is None


def test_next_funding_at_returns_none_on_implausible_interval() -> None:
    """Live data has had stale derivation rows with interval=2000h."""
    assert next_funding_at(2000, datetime.now(UTC)) is None
