"""Answers: "what did this market cost at settlement time T?" """

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


class SettlementPriceSource(Protocol):
    def price_at(self, symbol: Symbol, exchange: Exchange, at: datetime) -> Decimal | None:
        """Most recent mark at or before ``at`` - never a future sample."""
        ...
