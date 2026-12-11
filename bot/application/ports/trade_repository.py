"""TradeRepository - append-only journal of trades, plus targeted reads."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """One row in the trade journal."""

    position_id: PositionId
    symbol: Symbol
    long_exchange: Exchange
    short_exchange: Exchange
    opened_at: datetime
    closed_at: datetime
    long_entry_price: Price
    long_exit_price: Price
    short_entry_price: Price
    short_exit_price: Price
    quantity: Quantity  # always positive; same for both legs
    funding_received: Money
    realized_pnl: Money
    total_fees: Money
    close_reason: ExitReason
    # WHICH rule produced close_reason - reasons are shared between exit rules,
    # branches are not. None: manual/liquidation/legacy.
    close_branch: str | None = None


class TradeRepository(Protocol):
    async def append(self, trade: TradeRecord) -> None:
        """Append a new trade to the journal."""
        ...

    async def list_since(self, closed_at_min: datetime) -> Sequence[TradeRecord]:
        """All trades with closed_at >= closed_at_min, ordered ascending. Empty sequence if no matching
        trades.
        """
        ...
