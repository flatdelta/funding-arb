from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol


@dataclass(frozen=True, slots=True)
class LegBook:
    """One leg's latest measured book, as the liquidity gate saw it."""

    bid_ask_pct: Decimal
    depth_usd: Decimal


class LiquidityChecker(Protocol):
    async def score(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        notional_usd: Decimal,
    ) -> Ratio: ...

    def leg_book(self, *, symbol: Symbol, exchange: Exchange) -> LegBook | None:
        """The book `score` last read for this leg; None when there is none."""
        ...
