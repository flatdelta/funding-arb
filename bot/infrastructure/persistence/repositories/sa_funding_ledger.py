"""Implements the FundingLedger port. Composite key (position_id, exchange)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.persistence.models.support import FundingLedgerEntryModel


class SqlAlchemyFundingLedger:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_recorded(self, *, position_id: PositionId, exchange: Exchange) -> Money:
        row = await self._s.get(FundingLedgerEntryModel, (position_id.value, exchange.name))
        return Money(row.recorded_amount_usd) if row else Money.zero()

    async def last_recorded_at(self, *, position_id: PositionId, exchange: Exchange) -> datetime | None:
        row = await self._s.get(FundingLedgerEntryModel, (position_id.value, exchange.name))
        return row.recorded_at if row else None

    async def set_recorded(
        self,
        *,
        position_id: PositionId,
        exchange: Exchange,
        amount: Money,
    ) -> None:
        now = datetime.now(UTC)
        row = await self._s.get(FundingLedgerEntryModel, (position_id.value, exchange.name))
        if row is None:
            row = FundingLedgerEntryModel(
                position_id=position_id.value,
                exchange=exchange.name,
                recorded_amount_usd=amount.amount,
                recorded_at=now,
            )
            self._s.add(row)
        else:
            row.recorded_amount_usd = amount.amount
            row.recorded_at = now
