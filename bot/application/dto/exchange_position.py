"""ExchangePosition DTO - an open position as reported by the exchange."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class ExchangePosition:
    """Point-in-time snapshot of a single position leg on one exchange."""

    exchange: Exchange
    symbol: Symbol
    # Signed: positive = long, negative = short. Zero = flat (should usually be
    # filtered out by fetch_positions, but we allow it for consistency).
    quantity: Quantity
    entry_price: Price
    mark_price: Price | None  # may be None if exchange does not report it
    unrealized_pnl: Money
    leverage: Decimal
    observed_at: datetime

    @property
    def side(self) -> Side:
        """Derived from sign of quantity."""
        return Side.LONG if self.quantity.value > 0 else Side.SHORT

    @property
    def is_flat(self) -> bool:
        return self.quantity.value == 0
