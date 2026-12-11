"""Implements bot.application.ports.PositionRepository against the `positions` table. Tracks aggregates
passed to `save()` for the UnitOfWork's event-dispatch pass.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Numeric, cast, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.persistence.mappers.position_mapper import (
    model_to_position,
    position_to_model,
)
from bot.infrastructure.persistence.models.order_model import OrderModel
from bot.infrastructure.persistence.models.position_model import PositionModel
from bot.infrastructure.persistence.models.support import FundingLedgerEntryModel


class SqlAlchemyPositionRepository:
    """Implements PositionRepository Protocol over an AsyncSession."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tracker: _AggregateTracker,
    ) -> None:
        self._s = session
        self._tracker = tracker

    # Protocol - PositionRepository

    async def get(self, position_id: PositionId) -> Position | None:
        model = await self._s.get(PositionModel, position_id.value)
        if model is None:
            return None
        position = model_to_position(model)
        self._tracker.track(position)
        return position

    async def save(self, position: Position) -> None:
        # Preserve existing created_at if the row is already there; otherwise
        # stamp with now.
        existing = await self._s.get(PositionModel, position.id.value)
        now = datetime.now(tz=UTC)
        new_model = position_to_model(
            position,
            now=now,
            created_at=existing.created_at if existing else None,
        )
        if existing is not None:
            # Funding and fees are not state this aggregate owns - they are
            # projections of the funding ledger and of the orders table, and
            # several loops save a Position for reasons of their own. Writing
            # them here from an in-memory snapshot is a read-modify-write of
            # somebody else's number: whatever was accrued between this
            # object's load and its save is silently reverted.
            new_model.funding_received_usd = existing.funding_received_usd
            new_model.fees_paid_usd = existing.fees_paid_usd
        await self._s.merge(new_model)
        self._tracker.track(position)

    async def refresh_funding_from_ledger(self, position_id: PositionId) -> Money:
        """Set the funding total to the sum of the ledger's per-leg figures."""
        total = select(func.coalesce(func.sum(FundingLedgerEntryModel.recorded_amount_usd), 0)).where(
            FundingLedgerEntryModel.position_id == position_id.value
        )
        await self._s.execute(
            update(PositionModel)
            .where(PositionModel.id == position_id.value)
            .values(funding_received_usd=total.scalar_subquery())
        )
        return await self._read_decimal(PositionModel.funding_received_usd, position_id)

    async def add_fees(self, position_id: PositionId, delta: Money) -> None:
        """Add to the fee total in place - never load, add, and store back."""
        if delta.amount == 0:
            return
        await self._s.execute(
            update(PositionModel)
            .where(PositionModel.id == position_id.value)
            # The column's custom type binds Decimal as text, so the added
            # amount is cast explicitly - otherwise Postgres refuses to add
            # text to numeric.
            .values(fees_paid_usd=PositionModel.fees_paid_usd + cast(literal(str(delta.amount)), Numeric(38, 18)))
        )

    async def refresh_fees_from_orders(self, position_id: PositionId) -> Money:
        """Set the fee total to what the position's orders actually cost."""
        total = select(func.coalesce(func.sum(OrderModel.fees_paid_usd), 0)).where(
            OrderModel.position_id == position_id.value
        )
        await self._s.execute(
            update(PositionModel)
            .where(PositionModel.id == position_id.value)
            .values(fees_paid_usd=total.scalar_subquery())
        )
        return await self._read_decimal(PositionModel.fees_paid_usd, position_id)

    async def _read_decimal(self, column: InstrumentedAttribute[Decimal], position_id: PositionId) -> Money:
        value = await self._s.scalar(select(column).where(PositionModel.id == position_id.value))
        return Money(Decimal(str(value or 0)))

    async def list_by_state(self, state: PositionState) -> Sequence[Position]:
        stmt = select(PositionModel).where(PositionModel.state == state.value)
        result = await self._s.scalars(stmt)
        out = []
        for m in result.all():
            pos = model_to_position(m)
            self._tracker.track(pos)
            out.append(pos)
        return out

    async def list_open(self) -> Sequence[Position]:
        return await self.list_by_state(PositionState.OPEN)

    async def exists_open_for_symbol(self, symbol: Symbol) -> bool:
        stmt = (
            select(PositionModel.id)
            .where(
                PositionModel.state == PositionState.OPEN.value,
                PositionModel.symbol == symbol.value,
            )
            .limit(1)
        )
        result = await self._s.scalar(stmt)
        return result is not None


# Aggregate tracker (shared with UoW)


class _AggregateTracker:
    """Shared accumulator of aggregates that touched the current UoW. Used by the UnitOfWork to pull
    events after a successful commit.
    """

    def __init__(self) -> None:
        self._by_identity: dict[int, Position] = {}

    def track(self, position: Position) -> None:
        self._by_identity[id(position)] = position

    def drain(self) -> list[Position]:
        out = list(self._by_identity.values())
        self._by_identity.clear()
        return out
