"""Tests for PositionSizer domain service."""

from decimal import Decimal

import pytest

from bot.domain.services.position_sizer import PositionSizer
from bot.domain.value_objects.money import Price, Quantity


class TestPositionSizer:
    def setup_method(self):
        self.sizer = PositionSizer()

    def test_basic_sizing(self):
        qty = self.sizer.compute_quantity(
            notional_usd=Decimal("600"),
            entry_price=Price.of("60000"),
        )
        assert qty == Quantity(Decimal("0.01"))

    def test_small_price_gives_large_quantity(self):
        qty = self.sizer.compute_quantity(
            notional_usd=Decimal("600"),
            entry_price=Price.of("0.50"),
        )
        assert qty == Quantity(Decimal("1200"))

    def test_zero_notional_gives_zero_quantity(self):
        qty = self.sizer.compute_quantity(
            notional_usd=Decimal("0"),
            entry_price=Price.of("100"),
        )
        assert qty == Quantity(Decimal("0"))

    def test_raises_on_zero_price(self):
        from bot.domain.errors import InvalidQuantityError

        with pytest.raises(InvalidQuantityError, match="positive"):
            self.sizer.compute_quantity(
                notional_usd=Decimal("600"),
                entry_price=Price.of("-1"),
            )
