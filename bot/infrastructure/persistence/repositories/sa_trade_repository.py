"""Append-only journal implementation + targeted reads for reporting."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.application.ports.trade_repository import TradeRecord
from bot.infrastructure.persistence.mappers.trade_mapper import (
    model_to_trade,
    trade_to_model,
)
from bot.infrastructure.persistence.models.trade_model import TradeModel


class SqlAlchemyTradeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def append(self, trade: TradeRecord) -> None:
        now = datetime.now(tz=UTC)
        model = trade_to_model(trade, now=now)
        self._s.add(model)

    async def list_since(self, closed_at_min: datetime) -> Sequence[TradeRecord]:
        # Ensure tz-aware comparison (PG/SQLite with DateTime(timezone=True))
        if closed_at_min.tzinfo is None:
            closed_at_min = closed_at_min.replace(tzinfo=UTC)
        stmt = select(TradeModel).where(TradeModel.closed_at >= closed_at_min).order_by(TradeModel.closed_at.asc())
        result = await self._s.execute(stmt)
        return [model_to_trade(m) for m in result.scalars().all()]
