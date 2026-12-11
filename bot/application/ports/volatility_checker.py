"""Binary pre-trade gate: blocks symbols whose recent price volatility exceeds a configurable
threshold.
"""

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Symbol


class VolatilityChecker(Protocol):
    """Return True if the symbol's recent volatility is acceptable."""

    async def check(self, *, symbol: Symbol) -> bool: ...
