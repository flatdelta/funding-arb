"""MarketQuote - a snapshot of the top of an orderbook on one exchange for one symbol. Produced by
ExchangeGateway.get_quote(), consumed by use cases.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class MarketQuote:
    """Top-of-book snapshot from a single exchange."""

    symbol: Symbol
    exchange: Exchange
    bid: Price
    ask: Price
    bid_quantity: Quantity  # size on the best bid
    ask_quantity: Quantity  # size on the best ask
    timestamp: datetime

    @property
    def mid(self) -> Price:
        return Price((self.bid.value + self.ask.value) / 2)
