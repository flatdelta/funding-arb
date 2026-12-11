"""APP-scoped read-only implementation of PositionRepository that opens and closes a fresh session per
call. Used by use cases that need to list/query positions outside of a UoW transactional context
(EvaluateExitsUseCase, AccrueFundingUseCase for the initial read).
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.persistence.repositories.sa_position_repository import (
    SqlAlchemyPositionRepository,
    _AggregateTracker,
)


class StandalonePositionReader:
    """Implements PositionRepository (read-only) with per-call sessions."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def get(self, position_id: PositionId) -> Position | None:
        async with self._sf() as session:
            repo = SqlAlchemyPositionRepository(session, tracker=_AggregateTracker())
            return await repo.get(position_id)

    async def save(self, position: Position) -> None:
        raise RuntimeError("StandalonePositionReader is read-only; use UnitOfWork for writes")

    async def refresh_funding_from_ledger(self, position_id: PositionId) -> Money:
        raise RuntimeError("StandalonePositionReader is read-only; use UnitOfWork for writes")

    async def add_fees(self, position_id: PositionId, delta: Money) -> None:
        raise RuntimeError("StandalonePositionReader is read-only; use UnitOfWork for writes")

    async def refresh_fees_from_orders(self, position_id: PositionId) -> Money:
        raise RuntimeError("StandalonePositionReader is read-only; use UnitOfWork for writes")

    async def list_by_state(self, state: PositionState) -> Sequence[Position]:
        async with self._sf() as session:
            repo = SqlAlchemyPositionRepository(session, tracker=_AggregateTracker())
            return await repo.list_by_state(state)

    async def list_open(self) -> Sequence[Position]:
        return await self.list_by_state(PositionState.OPEN)

    async def exists_open_for_symbol(self, symbol: Symbol) -> bool:
        async with self._sf() as session:
            repo = SqlAlchemyPositionRepository(session, tracker=_AggregateTracker())
            return await repo.exists_open_for_symbol(symbol)
