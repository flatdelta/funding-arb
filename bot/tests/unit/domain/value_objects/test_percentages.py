"""Tests for the specialized percentage/ratio value objects."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.errors import InvalidPercentageError
from bot.domain.value_objects.percentages import (
    AnnualRate,
    FeeRate,
    Ratio,
    SlippagePct,
)


# Ratio


class TestRatio:
    def test_zero_and_one_constants(self):
        assert Ratio.zero().fraction == Decimal(0)
        assert Ratio.one().fraction == Decimal(1)

    def test_from_fraction_accepts_valid_values(self):
        assert Ratio.from_fraction("0.5").fraction == Decimal("0.5")
        assert Ratio.from_fraction(0).fraction == Decimal(0)
        assert Ratio.from_fraction(1).fraction == Decimal(1)

    def test_rejects_below_zero(self):
        with pytest.raises(InvalidPercentageError, match="out of range"):
            Ratio(Decimal("-0.0001"))

    def test_rejects_above_one(self):
        with pytest.raises(InvalidPercentageError, match="out of range"):
            Ratio(Decimal("1.0001"))

    def test_rejects_nan_and_infinity(self):
        with pytest.raises(InvalidPercentageError, match="finite"):
            Ratio(Decimal("NaN"))
        with pytest.raises(InvalidPercentageError, match="finite"):
            Ratio(Decimal("Infinity"))

    def test_rejects_non_decimal(self):
        with pytest.raises(InvalidPercentageError, match="must be Decimal"):
            Ratio(0.5)  # type: ignore[arg-type]

    def test_as_percent_property(self):
        assert Ratio.from_fraction("0.5").as_percent == Decimal("50")
        assert Ratio.from_fraction("0.001").as_percent == Decimal("0.1")

    def test_ordering(self):
        assert Ratio.from_fraction("0.3") < Ratio.from_fraction("0.5")
        assert Ratio.from_fraction("0.5") == Ratio.from_fraction("0.5")

    def test_addition_closed_in_range(self):
        r = Ratio.from_fraction("0.3") + Ratio.from_fraction("0.4")
        assert r.fraction == Decimal("0.7")

    def test_addition_overflow_raises(self):
        """Adding two ratios > 1 must raise - it's a domain bug, not a silent clamp."""
        with pytest.raises(InvalidPercentageError, match="out of range"):
            Ratio.from_fraction("0.7") + Ratio.from_fraction("0.5")

    def test_multiplication_by_scalar(self):
        r = Ratio.from_fraction("0.8") * 0
        assert r.fraction == Decimal(0)

    def test_multiplication_scalar_out_of_range_raises(self):
        with pytest.raises(InvalidPercentageError):
            Ratio.from_fraction("0.5") * 3  # 1.5 > 1


# FeeRate


class TestFeeRate:
    def test_zero(self):
        assert FeeRate.zero().fraction == Decimal(0)

    def test_construction_at_bounds(self):
        FeeRate(Decimal(0))  # allowed
        FeeRate(Decimal("0.01"))  # 1% allowed (upper bound)

    def test_rejects_negative(self):
        with pytest.raises(InvalidPercentageError):
            FeeRate(Decimal("-0.0001"))

    def test_rejects_too_high(self):
        """1.5% is implausible for a fee and surfaces as a bug."""
        with pytest.raises(InvalidPercentageError):
            FeeRate(Decimal("0.015"))

    def test_from_percent(self):
        assert FeeRate.from_percent("0.5").fraction == Decimal("0.005")

    def test_from_bps(self):
        # 5 bps = 0.05% = 0.0005
        assert FeeRate.from_bps(5).fraction == Decimal("0.0005")
        assert FeeRate.from_bps(10).fraction == Decimal("0.001")

    def test_addition(self):
        maker = FeeRate.from_bps(2)
        taker = FeeRate.from_bps(5)
        assert (maker + taker).fraction == Decimal("0.0007")

    def test_addition_overflow_raises(self):
        with pytest.raises(InvalidPercentageError):
            FeeRate.from_percent("0.6") + FeeRate.from_percent("0.6")


# SlippagePct


class TestSlippagePct:
    def test_construction_signed(self):
        SlippagePct(Decimal("-0.01"))
        SlippagePct(Decimal("0.01"))
        SlippagePct.zero()

    def test_from_percent(self):
        s = SlippagePct.from_percent("-0.5")
        assert s.fraction == Decimal("-0.005")

    def test_rejects_out_of_range(self):
        with pytest.raises(InvalidPercentageError):
            SlippagePct(Decimal("0.06"))
        with pytest.raises(InvalidPercentageError):
            SlippagePct(Decimal("-0.06"))

    def test_negation(self):
        s = SlippagePct.from_percent("-0.5")
        assert (-s).fraction == Decimal("0.005")

    def test_abs_fraction(self):
        assert SlippagePct.from_percent("-1.5").abs_fraction == Decimal("0.015")


# AnnualRate


class TestAnnualRate:
    def test_zero(self):
        assert AnnualRate.zero().fraction == Decimal(0)

    def test_from_percent_large_values(self):
        """Real funding rate APRs can hit several hundred percent."""
        apr = AnnualRate.from_percent("600")
        assert apr.fraction == Decimal("6")
        assert apr.as_percent == Decimal("600")

    def test_rejects_outrageous_values(self):
        with pytest.raises(InvalidPercentageError):
            AnnualRate(Decimal("1100"))  # 110000%
        with pytest.raises(InvalidPercentageError):
            AnnualRate(Decimal("-1100"))

    def test_arithmetic(self):
        a = AnnualRate.from_percent("100")
        b = AnnualRate.from_percent("50")
        assert (a + b).as_percent == Decimal("150")
        assert (a - b).as_percent == Decimal("50")
        assert (-a).as_percent == Decimal("-100")

    def test_ordering(self):
        assert AnnualRate.from_percent("100") < AnnualRate.from_percent("200")


# Cross-type safety: the whole point of splitting Percentage into four types


class TestCrossTypeSafety:
    def test_ratio_plus_fee_rate_is_not_defined(self):
        """This is the core guarantee: a Ratio and a FeeRate cannot be added."""
        r = Ratio.from_fraction("0.5")
        f = FeeRate.from_bps(2)
        with pytest.raises(TypeError):
            _ = r + f  # type: ignore[operator]

    def test_ratio_plus_annual_rate_is_not_defined(self):
        r = Ratio.from_fraction("0.5")
        a = AnnualRate.from_percent("100")
        with pytest.raises(TypeError):
            _ = r + a  # type: ignore[operator]

    def test_slippage_plus_fee_rate_is_not_defined(self):
        s = SlippagePct.from_percent("-0.1")
        f = FeeRate.from_bps(2)
        with pytest.raises(TypeError):
            _ = s + f  # type: ignore[operator]
