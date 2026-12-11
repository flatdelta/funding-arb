"""Tracks per-position, per-exchange cumulative funding already recorded on the Position aggregate.
This prevents double-accrual when the bot restarts or when exchange API returns overlapping data.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange


class FundingLedger(Protocol):
    async def get_recorded(self, *, position_id: PositionId, exchange: Exchange) -> Money: ...
    async def set_recorded(self, *, position_id: PositionId, exchange: Exchange, amount: Money) -> None: ...
    async def last_recorded_at(self, *, position_id: PositionId, exchange: Exchange) -> datetime | None:
        """When this leg's cumulative funding last moved, or None if never."""
        ...
