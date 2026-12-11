"""NullTradabilityChecker - allows all symbols on all exchanges."""

from __future__ import annotations

from bot.domain.value_objects.symbol import Exchange, Symbol


class NullTradabilityChecker:
    """TradabilityChecker that considers everything tradable."""

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        return True

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        return True
