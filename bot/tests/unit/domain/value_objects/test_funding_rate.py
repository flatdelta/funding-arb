from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.errors import InvalidFundingIntervalError
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import AnnualRate


class TestFundingRateConstruction:
    def test_valid_intervals(self):
        for iv in (1, 2, 4, 8):
            fr = FundingRate.of_raw("0.0001", interval_hours=iv)
            assert fr.interval_hours == iv
            assert fr.raw == Decimal("0.0001")

    def test_zero_factory(self):
        fr = FundingRate.zero(interval_hours=8)
        assert fr.raw == Decimal(0)
        assert fr.interval_hours == 8

    @pytest.mark.parametrize("bad_interval", [0, 3, 5, 6, 7, -1])
    def test_invalid_interval_raises(self, bad_interval):
        with pytest.raises(InvalidFundingIntervalError):
            FundingRate.of_raw("0.0001", interval_hours=bad_interval)

    @pytest.mark.parametrize("daily_interval", [12, 24])
    def test_half_day_and_daily_intervals_supported(self, daily_interval):
        """mexc tradfi perps (US30, *STOCK) genuinely settle every 24h; the daemon's canonical set
        (shared.funding_cadence) has always included 12/24.
        """
        fr = FundingRate.of_raw("0.0024", interval_hours=daily_interval)
        assert fr.hourly == Decimal("0.0024") / daily_interval

    def test_rejects_nan(self):
        with pytest.raises(InvalidFundingIntervalError):
            FundingRate(Decimal("NaN"), 8)

    def test_rejects_infinity(self):
        with pytest.raises(InvalidFundingIntervalError):
            FundingRate(Decimal("Infinity"), 8)

    def test_is_frozen(self):
        fr = FundingRate.of_raw("0.0001", interval_hours=8)
        with pytest.raises(AttributeError):
            fr.raw = Decimal("0.0002")  # type: ignore[misc]


class TestFundingRateNormalization:
    """The structural test: a 1h rate and an 8h rate numerically equal must normalize DIFFERENTLY, and
    all three properties must be consistent.
    """

    def test_hourly_vs_native(self):
        fr_8h = FundingRate.of_raw("0.0001", interval_hours=8)
        fr_1h = FundingRate.of_raw("0.0001", interval_hours=1)

        assert fr_8h.hourly == Decimal("0.0001") / Decimal(8)
        assert fr_1h.hourly == Decimal("0.0001")

        # The hourly view reveals: fr_1h yields 8x more than fr_8h
        assert fr_1h.hourly == fr_8h.hourly * Decimal(8)

    def test_rate_8h_is_hourly_times_8(self):
        for iv in (1, 4, 8):
            fr = FundingRate.of_raw("0.0001", interval_hours=iv)
            assert fr.rate_8h == fr.hourly * Decimal(8)

    def test_apr_is_rate8h_times_1095(self):
        fr = FundingRate.of_raw("0.0001", interval_hours=8)
        expected_apr = Decimal("0.0001") * Decimal(1095)
        assert fr.apr.fraction == expected_apr

    def test_apr_returns_annual_rate_type(self):
        fr = FundingRate.of_raw("0.0001", interval_hours=8)
        assert isinstance(fr.apr, AnnualRate)

    def test_known_apr_values(self):
        # 0.0001 per 8h -> ~10.95% APR
        apr_8h = FundingRate.of_raw("0.0001", interval_hours=8).apr
        assert apr_8h.as_percent == Decimal("10.95")

        # 0.0001 per 1h -> 8x that, ~87.60% APR
        apr_1h = FundingRate.of_raw("0.0001", interval_hours=1).apr
        assert apr_1h.as_percent == Decimal("87.60")

        # 0.0001 per 4h -> 2x the 8h case
        apr_4h = FundingRate.of_raw("0.0001", interval_hours=4).apr
        assert apr_4h.as_percent == Decimal("21.90")

    def test_negative_rate_yields_negative_apr(self):
        fr = FundingRate.of_raw("-0.0002", interval_hours=8)
        assert fr.apr.fraction < 0


class TestFundingRateComparison:
    """Comparing rates across intervals must use hourly normalization."""

    def test_is_larger_than_respects_interval(self):
        fr_1h = FundingRate.of_raw("0.00005", interval_hours=1)
        fr_8h = FundingRate.of_raw("0.0001", interval_hours=8)

        # Naive string comparison would say fr_8h > fr_1h (0.0001 > 0.00005).
        assert fr_1h.is_larger_than(fr_8h)
        assert not fr_8h.is_larger_than(fr_1h)

    def test_equal_hourly_rates_neither_is_larger(self):
        # 0.00008 per 1h == 0.00064 per 8h
        fr_1h = FundingRate.of_raw("0.00008", interval_hours=1)
        fr_8h = FundingRate.of_raw("0.00064", interval_hours=8)

        assert not fr_1h.is_larger_than(fr_8h)
        assert not fr_8h.is_larger_than(fr_1h)


class TestFundingRateEquality:
    def test_same_raw_same_interval_are_equal(self):
        fr1 = FundingRate.of_raw("0.0001", interval_hours=8)
        fr2 = FundingRate.of_raw("0.0001", interval_hours=8)
        assert fr1 == fr2
        assert hash(fr1) == hash(fr2)

    def test_same_raw_different_interval_are_not_equal(self):
        """This is the guarantee."""
        fr1h = FundingRate.of_raw("0.0001", interval_hours=1)
        fr8h = FundingRate.of_raw("0.0001", interval_hours=8)
        assert fr1h != fr8h


class TestNoImplicitArithmetic:
    """FundingRates cannot be added, subtracted, or compared with < / > directly."""

    def test_addition_not_supported(self):
        fr1 = FundingRate.of_raw("0.0001", interval_hours=8)
        fr2 = FundingRate.of_raw("0.0001", interval_hours=8)
        with pytest.raises(TypeError):
            _ = fr1 + fr2  # type: ignore[operator]

    def test_subtraction_not_supported(self):
        fr1 = FundingRate.of_raw("0.0001", interval_hours=8)
        fr2 = FundingRate.of_raw("0.00005", interval_hours=1)
        with pytest.raises(TypeError):
            _ = fr1 - fr2  # type: ignore[operator]
