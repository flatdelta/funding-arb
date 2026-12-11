"""Answers: "can this symbol be traded on this exchange right now?" """

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


class TradabilityChecker(Protocol):
    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Return True if the symbol can be entered on the exchange right now."""
        ...

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Return True if the venue still lists this market at all."""
        ...
