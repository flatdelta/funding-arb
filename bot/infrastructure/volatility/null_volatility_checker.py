"""NullVolatilityChecker - always passes. Used when check is disabled."""

from __future__ import annotations

from bot.domain.value_objects.symbol import Symbol


class NullVolatilityChecker:
    """Implements VolatilityChecker protocol. Always returns True."""

    async def check(self, *, symbol: Symbol) -> bool:
        return True
