"""PositionSizer - domain service for computing order quantities."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.value_objects.money import Price, Quantity


class PositionSizer:
    """Computes position quantity from a USD budget and current price."""

    def compute_quantity(
        self,
        *,
        notional_usd: Decimal,
        entry_price: Price,
    ) -> Quantity:
        """Divide notional by price to get asset quantity."""
        if entry_price.value <= 0:  # pragma: no cover - Price VO already guards positive at construction
            raise ValueError(f"entry_price must be positive, got {entry_price.value}")
        return Quantity(notional_usd / entry_price.value)
