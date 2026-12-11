"""Answers: "has this venue ANNOUNCED it is delisting this symbol?" """

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


class PendingDelistings(Protocol):
    def blocks(self, symbol: Symbol, exchange: Exchange) -> bool:
        """True when the venue has an announced, still-listed delisting."""
        ...
