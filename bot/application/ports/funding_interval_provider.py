"""Single source of truth for funding interval metadata. Consumers ask "how often does this exchange
settle funding for this pair?" and get back a number of hours.
"""

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


class FundingIntervalProvider(Protocol):
    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        """Return the funding settlement interval in whole hours."""
        ...

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        """Synchronous peek into the cache."""
        ...
