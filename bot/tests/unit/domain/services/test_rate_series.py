"""Tests for RateSeries value object."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol


def _sym() -> Symbol:
    return Symbol("BTCUSDT")


def _exch() -> Exchange:
    return Exchange("binance")


def _at(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 4, day, hour, tzinfo=UTC)


def _sample(day: int, hour: int = 12, raw: str = "0.0001") -> RateSample:
    return RateSample(
        timestamp=_at(day, hour),
        rate=FundingRate.of_raw(raw, interval_hours=8),
    )


class TestConstruction:
    def test_empty_factory(self):
        s = RateSeries.empty(symbol=_sym(), exchange=_exch())
        assert len(s) == 0
        assert s.is_empty

    def test_from_iterable_sorts_by_timestamp(self):
        s = RateSeries.from_iterable(
            symbol=_sym(),
            exchange=_exch(),
            samples=[_sample(5), _sample(3), _sample(4)],
        )
        assert [x.timestamp for x in s.samples] == [_at(3), _at(4), _at(5)]

    def test_rejects_unsorted_direct_construction(self):
        samples = (_sample(5), _sample(3))
        with pytest.raises(ValueError, match="sorted"):
            RateSeries(symbol=_sym(), exchange=_exch(), samples=samples)


class TestNearestWithin:
    def test_returns_nearest(self):
        s = RateSeries.from_iterable(
            symbol=_sym(),
            exchange=_exch(),
            samples=[_sample(3, 10), _sample(3, 14)],
        )
        nearest = s.nearest_within(_at(3, 13), tolerance_hours=2)
        assert nearest is not None
        assert nearest.timestamp == _at(3, 14)

    def test_returns_none_when_all_out_of_tolerance(self):
        s = RateSeries.from_iterable(
            symbol=_sym(),
            exchange=_exch(),
            samples=[_sample(3, 10)],
        )
        # 13 hours later; tolerance only 2
        assert s.nearest_within(_at(3, 23), tolerance_hours=2) is None

    def test_returns_none_on_empty_series(self):
        s = RateSeries.empty(symbol=_sym(), exchange=_exch())
        assert s.nearest_within(_at(3, 10), tolerance_hours=2) is None


class TestInRange:
    def test_inclusive_bounds(self):
        s = RateSeries.from_iterable(
            symbol=_sym(),
            exchange=_exch(),
            samples=[_sample(3), _sample(4), _sample(5), _sample(6)],
        )
        result = s.in_range(start=_at(4), end=_at(5))
        assert [x.timestamp for x in result] == [_at(4), _at(5)]

    def test_empty_range(self):
        s = RateSeries.from_iterable(
            symbol=_sym(),
            exchange=_exch(),
            samples=[_sample(3), _sample(5)],
        )
        result = s.in_range(start=_at(10), end=_at(11))
        assert result == ()
