"""NullLiquidityChecker - always returns Ratio.one() (no liquidity penalty). Used when orderbook-depth
checking is disabled or during dry-run/backtest.
"""

from __future__ import annotations

from decimal import Decimal

from bot.application.ports.liquidity_checker import LegBook
from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol


class NullLiquidityChecker:
    """Implements bot.application.ports.LiquidityChecker. Always max score."""

    async def score(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        notional_usd: Decimal,
    ) -> Ratio:
        return Ratio.one()

    def leg_book(self, *, symbol: Symbol, exchange: Exchange) -> LegBook | None:
        return None
