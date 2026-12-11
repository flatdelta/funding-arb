"""Tests for Spread - composition of two FundingRates."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import AnnualRate
from bot.domain.value_objects.spread import Spread


def _fr(raw: str, iv: int) -> FundingRate:
    return FundingRate.of_raw(raw, interval_hours=iv)


class TestSpreadBasics:
    def test_hourly_is_short_minus_long_normalized(self):
        # short_rate pays us 0.0001/1h; long_rate costs us 0.00005/1h; net 0.00005
        sp = Spread(long_rate=_fr("0.00005", 1), short_rate=_fr("0.0001", 1))
        assert sp.hourly == Decimal("0.00005")

    def test_cross_interval_uses_hourly_norm(self):
        # long: 0.0001 per 8h = 0.0000125/h short: 0.0001 per 1h = 0.0001/h
        # spread hourly: 0.0000875
        sp = Spread(long_rate=_fr("0.0001", 8), short_rate=_fr("0.0001", 1))
        assert sp.hourly == Decimal("0.0000875")

    def test_is_positive(self):
        pos = Spread(long_rate=_fr("0.00005", 8), short_rate=_fr("0.0001", 8))
        neg = Spread(long_rate=_fr("0.0001", 8), short_rate=_fr("0.00005", 8))
        assert pos.is_positive
        assert not neg.is_positive

    def test_is_positive_at_zero(self):
        flat = Spread(long_rate=_fr("0.0001", 8), short_rate=_fr("0.0001", 8))
        assert flat.is_positive  # zero counts as non-negative


class TestSpreadViews:
    def test_rate_8h_equals_hourly_times_8(self):
        sp = Spread(long_rate=_fr("0.00001", 1), short_rate=_fr("0.0001", 1))
        assert sp.rate_8h == sp.hourly * Decimal(8)

    def test_apr_type_is_annual_rate(self):
        sp = Spread(long_rate=_fr("0.00001", 1), short_rate=_fr("0.0001", 1))
        assert isinstance(sp.apr, AnnualRate)

    def test_apr_is_rate_8h_times_1095(self):
        sp = Spread(long_rate=_fr("0.00005", 8), short_rate=_fr("0.0001", 8))
        # hourly = (0.0001 - 0.00005) / 8 = 0.00000625 rate_8h 0.00005, apr
        # 0.05475 (~ 5.475%)
        assert sp.apr.fraction == Decimal("0.05475")


class TestSpreadInvert:
    def test_invert_negates_hourly(self):
        sp = Spread(long_rate=_fr("0.00005", 8), short_rate=_fr("0.0001", 8))
        inv = sp.invert()
        assert inv.hourly == -sp.hourly

    def test_invert_twice_returns_equivalent(self):
        sp = Spread(long_rate=_fr("0.00005", 4), short_rate=_fr("0.0001", 8))
        assert sp.invert().invert().hourly == sp.hourly


class TestSpreadEquality:
    def test_equal_spreads_hash_same(self):
        a = Spread(long_rate=_fr("0.0001", 8), short_rate=_fr("0.0002", 8))
        b = Spread(long_rate=_fr("0.0001", 8), short_rate=_fr("0.0002", 8))
        assert a == b
        assert hash(a) == hash(b)
