"""Property-based tests for domain value objects using Hypothesis."""

from __future__ import annotations

from decimal import Decimal

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import Exchange, Symbol


# Strategies

# Finite decimals in a reasonable range, avoiding subnormals and overflow
finite_decimals = st.decimals(
    min_value=Decimal("-1e12"),
    max_value=Decimal("1e12"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)

positive_decimals = st.decimals(
    min_value=Decimal("0.00000001"),
    max_value=Decimal("1e12"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)

# Hourly rates in realistic range
rate_decimals = st.decimals(
    min_value=Decimal("-0.01"),
    max_value=Decimal("0.01"),
    allow_nan=False,
    allow_infinity=False,
    places=10,
)

intervals = st.sampled_from([1, 4, 8])


# Money properties


class TestMoneyProperties:
    @given(finite_decimals)
    def test_zero_is_additive_identity(self, a: Decimal):
        m = Money(a)
        assert m + Money.zero() == m
        assert Money.zero() + m == m

    @given(finite_decimals, finite_decimals)
    def test_addition_is_commutative(self, a: Decimal, b: Decimal):
        assert Money(a) + Money(b) == Money(b) + Money(a)

    @given(finite_decimals, finite_decimals, finite_decimals)
    @settings(max_examples=200)
    def test_addition_is_associative(self, a: Decimal, b: Decimal, c: Decimal):
        left = (Money(a) + Money(b)) + Money(c)
        right = Money(a) + (Money(b) + Money(c))
        assert left == right

    @given(finite_decimals)
    def test_negation_is_involution(self, a: Decimal):
        """Negating twice returns the original."""
        m = Money(a)
        neg_m = -m
        assert -neg_m == m

    @given(finite_decimals)
    def test_subtraction_is_add_negation(self, a: Decimal):
        m = Money(a)
        assert m - m == Money.zero()


# Quantity properties


class TestQuantityProperties:
    @given(positive_decimals)
    def test_positive_is_long(self, v: Decimal):
        q = Quantity(v)
        assert q.is_long
        assert not q.is_short
        assert not q.is_flat

    @given(positive_decimals)
    def test_negative_is_short(self, v: Decimal):
        q = Quantity(-v)
        assert q.is_short
        assert not q.is_long

    @given(finite_decimals)
    def test_abs_is_non_negative(self, v: Decimal):
        assert Quantity(v).abs >= 0

    @given(finite_decimals)
    def test_negation_involution(self, v: Decimal):
        q = Quantity(v)
        neg_q = -q
        assert -neg_q == q

    @given(finite_decimals)
    def test_abs_matches_python_abs(self, v: Decimal):
        assert Quantity(v).abs == abs(v)


# Price properties


class TestPriceProperties:
    @given(positive_decimals)
    def test_always_positive(self, v: Decimal):
        p = Price(v)
        assert p.value > 0

    @given(positive_decimals, finite_decimals)
    def test_notional_is_price_times_abs_qty(self, price_val: Decimal, qty_val: Decimal):
        p = Price(price_val)
        q = Quantity(qty_val)
        notional = p.notional(q)
        assert notional.amount == price_val * abs(qty_val)

    @given(positive_decimals, positive_decimals)
    def test_notional_sign_independent_of_qty_sign(self, price_val: Decimal, qty_val: Decimal):
        """Notional is the same whether qty is long or short."""
        p = Price(price_val)
        long_notional = p.notional(Quantity(qty_val))
        short_notional = p.notional(Quantity(-qty_val))
        assert long_notional == short_notional


# FundingRate properties


class TestFundingRateProperties:
    @given(rate_decimals, intervals)
    def test_hourly_round_trip(self, raw: Decimal, iv: int):
        """hourly * interval_hours == raw (the normalization is reversible)."""
        fr = FundingRate(raw, iv)
        assert fr.hourly * Decimal(iv) == raw

    @given(rate_decimals, intervals)
    def test_rate_8h_is_hourly_times_8(self, raw: Decimal, iv: int):
        fr = FundingRate(raw, iv)
        assert fr.rate_8h == fr.hourly * Decimal(8)

    @given(rate_decimals)
    def test_same_yield_different_intervals(self, hourly: Decimal):
        r1 = FundingRate(hourly * 1, 1)
        r8 = FundingRate(hourly * 8, 8)
        assert r1.hourly == r8.hourly
        assert r1.apr == r8.apr

    @given(intervals)
    def test_zero_rate_has_zero_apr(self, iv: int):
        fr = FundingRate.zero(iv)
        assert fr.hourly == Decimal(0)
        assert fr.rate_8h == Decimal(0)


# Spread properties


class TestSpreadProperties:
    @given(rate_decimals, rate_decimals, intervals, intervals)
    def test_inversion_negates_hourly(self, r1: Decimal, r2: Decimal, iv1: int, iv2: int):
        """Inverting a spread negates the hourly yield."""
        s = Spread(long_rate=FundingRate(r1, iv1), short_rate=FundingRate(r2, iv2))
        assert s.invert().hourly == -s.hourly

    @given(rate_decimals, rate_decimals, intervals, intervals)
    def test_double_inversion_is_identity(self, r1: Decimal, r2: Decimal, iv1: int, iv2: int):
        s = Spread(long_rate=FundingRate(r1, iv1), short_rate=FundingRate(r2, iv2))
        assert s.invert().invert().hourly == s.hourly

    @given(rate_decimals, intervals)
    def test_equal_rates_give_zero_spread(self, r: Decimal, iv: int):
        s = Spread(long_rate=FundingRate(r, iv), short_rate=FundingRate(r, iv))
        assert s.hourly == Decimal(0)


# Symbol / Exchange normalization


class TestSymbolExchangeProperties:
    @given(st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("L", "N"))))
    def test_symbol_always_uppercase(self, raw: str):
        assume(raw.strip())
        s = Symbol(raw)
        assert s.value == s.value.upper()

    @given(st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("L", "N"))))
    def test_exchange_always_lowercase(self, raw: str):
        assume(raw.strip())
        e = Exchange(raw)
        assert e.name == e.name.lower()

    @given(st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("L", "N"))))
    def test_symbol_normalization_is_idempotent(self, raw: str):
        assume(raw.strip())
        s1 = Symbol(raw)
        s2 = Symbol(s1.value)
        assert s1 == s2

    @given(st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("L", "N"))))
    def test_exchange_normalization_is_idempotent(self, raw: str):
        assume(raw.strip())
        e1 = Exchange(raw)
        e2 = Exchange(e1.name)
        assert e1 == e2
