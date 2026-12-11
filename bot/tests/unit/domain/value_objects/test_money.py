"""Tests for Money, Price, Quantity."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.errors import InvalidQuantityError
from bot.domain.value_objects.money import Money, Price, Quantity


class TestMoney:
    def test_zero_and_usd_factories(self):
        assert Money.zero().amount == Decimal(0)
        assert Money.usd("100.50").amount == Decimal("100.50")

    def test_can_be_negative(self):
        """PnL can be negative - Money is signed."""
        m = Money.usd("-10")
        assert m.amount == Decimal(-10)

    def test_rejects_nan(self):
        with pytest.raises(InvalidQuantityError):
            Money(Decimal("NaN"))

    def test_rejects_non_decimal(self):
        with pytest.raises(InvalidQuantityError):
            Money(100.50)  # type: ignore[arg-type]

    def test_addition(self):
        assert (Money.usd("10") + Money.usd("5")).amount == Decimal(15)

    def test_subtraction(self):
        assert (Money.usd("10") - Money.usd("15")).amount == Decimal(-5)

    def test_negation(self):
        assert (-Money.usd("10")).amount == Decimal(-10)

    def test_ordering(self):
        assert Money.usd("5") < Money.usd("10")
        assert Money.usd("-5") < Money.zero()

    def test_hashable(self):
        assert hash(Money.usd("10")) == hash(Money.usd("10"))


class TestQuantity:
    def test_zero(self):
        q = Quantity.zero()
        assert q.value == 0
        assert q.is_flat
        assert not q.is_long
        assert not q.is_short

    def test_long_quantity(self):
        q = Quantity(Decimal("1.5"))
        assert q.is_long
        assert not q.is_short
        assert q.abs == Decimal("1.5")

    def test_short_quantity(self):
        q = Quantity(Decimal("-1.5"))
        assert q.is_short
        assert not q.is_long
        assert q.abs == Decimal("1.5")

    def test_negation_flips_side(self):
        long_q = Quantity(Decimal("2"))
        assert (-long_q).is_short

    def test_rejects_nan(self):
        with pytest.raises(InvalidQuantityError):
            Quantity(Decimal("NaN"))


class TestPrice:
    def test_positive_required(self):
        with pytest.raises(InvalidQuantityError, match="positive"):
            Price(Decimal(0))
        with pytest.raises(InvalidQuantityError, match="positive"):
            Price(Decimal("-1"))

    def test_of_factory(self):
        p = Price.of("100.25")
        assert p.value == Decimal("100.25")

    def test_notional_uses_absolute_quantity(self):
        p = Price.of("2")
        # Long position
        assert p.notional(Quantity(Decimal("10"))).amount == Decimal(20)
        # Short position: notional is abs-valued, not signed
        assert p.notional(Quantity(Decimal("-10"))).amount == Decimal(20)

    def test_notional_flat_is_zero(self):
        p = Price.of("100")
        assert p.notional(Quantity.zero()).amount == Decimal(0)

    def test_rejects_nan(self):
        with pytest.raises(InvalidQuantityError):
            Price(Decimal("NaN"))
