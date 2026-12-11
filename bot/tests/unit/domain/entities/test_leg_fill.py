"""Tests for LegFill value object."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill
from bot.domain.errors import InvalidQuantityError
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.side import Side


class TestLegFill:
    def test_valid_long_fill(self):
        fill = LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.5")),
            price=Price.of("100"),
        )
        assert fill.side is Side.LONG
        assert fill.quantity.is_long

    def test_valid_short_fill(self):
        fill = LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.5")),
            price=Price.of("100"),
        )
        assert fill.side is Side.SHORT
        assert fill.quantity.is_short

    def test_long_with_negative_quantity_rejected(self):
        with pytest.raises(InvalidQuantityError):
            LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("-0.5")),  # wrong!
                price=Price.of("100"),
            )

    def test_short_with_positive_quantity_rejected(self):
        with pytest.raises(InvalidQuantityError):
            LegFill(
                exchange="binance",
                side=Side.SHORT,
                quantity=Quantity(Decimal("0.5")),  # wrong!
                price=Price.of("100"),
            )

    def test_flat_quantity_is_rejected_on_both_sides(self):
        """A zero-quantity fill is meaningless; the invariants require the side and sign of quantity to
        agree, and zero is neither.
        """
        with pytest.raises(InvalidQuantityError):
            LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity.zero(),
                price=Price.of("100"),
            )
        with pytest.raises(InvalidQuantityError):
            LegFill(
                exchange="aster",
                side=Side.SHORT,
                quantity=Quantity.zero(),
                price=Price.of("100"),
            )

    def test_notional_uses_absolute_quantity(self):
        long_fill = LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("2")),
            price=Price.of("100"),
        )
        short_fill = LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-2")),
            price=Price.of("100"),
        )
        assert long_fill.notional.amount == Decimal(200)
        assert short_fill.notional.amount == Decimal(200)
