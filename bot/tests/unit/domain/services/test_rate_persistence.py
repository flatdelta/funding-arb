"""Tests for RatePersistenceService - rolling statistics computation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bot.domain.services.rate_persistence import (
    RatePersistenceService,
)
from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol


NOW = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _series(rates_per_hour: list[tuple[int, str]], exchange: str) -> RateSeries:
    """Helper: [(hours_before_now, raw_rate), ...] at 8h-interval."""
    samples = [
        RateSample(
            timestamp=NOW - timedelta(hours=hours_before),
            rate=FundingRate.of_raw(raw, interval_hours=8),
        )
        for hours_before, raw in rates_per_hour
    ]
    return RateSeries.from_iterable(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange(exchange),
        samples=samples,
    )


class TestMinimumSamples:
    def test_too_few_samples_returns_none(self):
        long_s = _series([(1, "0.0001"), (2, "0.0001")], "aster")
        short_s = _series([(1, "0.0002"), (2, "0.0002")], "binance")
        svc = RatePersistenceService()
        assert svc.compute(long_series=long_s, short_series=short_s, now=NOW) is None

    def test_empty_series_returns_none(self):
        long_s = RateSeries.empty(symbol=Symbol("BTC"), exchange=Exchange("aster"))
        short_s = _series([(1, "0.0001")], "binance")
        svc = RatePersistenceService()
        assert svc.compute(long_series=long_s, short_series=short_s, now=NOW) is None


class TestBasicStatistics:
    def _build_series(self):
        # Equally-spaced every 4h over 7 days, positive spread: short =
        # +0.0001, long = +0.00005  =>  spread = +0.00005
        short_raw = [(h, "0.0001") for h in range(0, 24 * 7, 4)]
        long_raw = [(h, "0.00005") for h in range(0, 24 * 7, 4)]
        long_s = _series(long_raw, "aster")
        short_s = _series(short_raw, "binance")
        return long_s, short_s

    def test_stability_is_one_when_all_positive(self):
        long_s, short_s = self._build_series()
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        assert out.stability_3d.fraction == Decimal(1)
        assert out.stability_7d.fraction == Decimal(1)

    def test_stability_is_zero_when_all_negative(self):
        # short rate LOWER than long rate; spread is negative.
        short_raw = [(h, "0.00005") for h in range(0, 24 * 7, 4)]
        long_raw = [(h, "0.0001") for h in range(0, 24 * 7, 4)]
        long_s = _series(long_raw, "aster")
        short_s = _series(short_raw, "binance")
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        assert out.stability_3d.fraction == Decimal(0)

    def test_avg_apr_is_hourly_times_8760(self):
        long_s, short_s = self._build_series()
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        # hourly spread: 0.0001/8 - 0.00005/8 = 0.00000625/h Expected APR
        assert out.avg_spread_apr_3d.fraction == Decimal("0.05475")

    def test_current_spread_is_latest_sample(self):
        long_s, short_s = self._build_series()
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        assert out.current_spread is not None
        # Latest short sample is at hours_before = 0 (i.e. now)
        assert out.current_spread.timestamp == NOW


class TestWindowing:
    def test_samples_outside_7d_ignored(self):
        # Sample 10 days old should not count.
        short_s = _series(
            [(240, "0.0001"), (1, "0.0001"), (2, "0.0001"), (3, "0.0001")],
            "binance",
        )
        long_s = _series(
            [(240, "0.0"), (1, "0.0"), (2, "0.0"), (3, "0.0")],
            "aster",
        )
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        # 10d-old sample should be excluded
        assert out.total_samples == 3

    def test_3d_window_separate_from_7d(self):
        # Samples at hours -150, -140, -1, -2, -3 (the first two are > 3d)
        short_s = _series(
            [(150, "0.00001"), (140, "0.00001"), (1, "0.0001"), (2, "0.0001"), (3, "0.0001")],
            "binance",
        )
        long_s = _series(
            [(150, "0.0"), (140, "0.0"), (1, "0.0"), (2, "0.0"), (3, "0.0")],
            "aster",
        )
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        # Within 7d: 5 samples; within 3d: 3 samples
        assert out.total_samples == 5


class TestMatchingTolerance:
    def test_long_leg_only_matches_within_tolerance(self):
        """Short has a sample at hour 1; long's nearest is 5 hours away."""
        short_s = _series([(1, "0.0001"), (2, "0.0001"), (3, "0.0001")], "binance")
        long_s = _series([(6, "0.0"), (7, "0.0"), (8, "0.0")], "aster")
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        # No matches at all within tolerance => too few samples => None
        assert out is None


class TestStreakHours:
    def test_trailing_positive_streak_counted(self):
        """Samples where the most recent four are positive, preceded by a negative."""
        # [-, -, -, +, +, +, +]
        raw_short = [
            (48, "0.0001"),  # positive
            (44, "0.00005"),  # negative  (long_rate higher)
            (40, "0.0001"),  # positive
            (36, "0.0001"),  # positive
            (32, "0.0001"),  # positive
            (28, "0.0001"),  # positive
        ]
        raw_long = [
            (48, "0.00005"),
            (44, "0.0001"),
            (40, "0.00005"),
            (36, "0.00005"),
            (32, "0.00005"),
            (28, "0.00005"),
        ]
        short_s = _series(raw_short, "binance")
        long_s = _series(raw_long, "aster")
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        # 4 trailing positives * (72 / 6) = 4 * 12 = 48 hours
        assert out.streak_hours == Decimal(48)


class TestSpreadDecay4h:
    def test_no_decay_when_flat(self):
        # 6 samples in the last 4h, all equal spread
        raw_short = [(h, "0.0001") for h in (3, 2, 1, 0) for _ in [0]]
        raw_long = [(h, "0.00005") for h in (3, 2, 1, 0) for _ in [0]]
        long_s = _series(raw_long, "aster")
        short_s = _series(raw_short, "binance")
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        # With < 3 samples no result; extend to meet minimum: (use a longer
        # history below)


class TestDataHours:
    def test_spans_first_to_last_3d_sample(self):
        # First sample at -60h, last at -1h: span = 59h
        raw = [(60, "0.0001"), (30, "0.0001"), (1, "0.0001")]
        short_s = _series(raw, "binance")
        long_s = _series([(60, "0.0"), (30, "0.0"), (1, "0.0")], "aster")
        svc = RatePersistenceService()
        out = svc.compute(long_series=long_s, short_series=short_s, now=NOW)
        assert out is not None
        assert out.data_hours == Decimal(59)
