"""Implements bot.application.ports.UnitOfWork. One UoW == one AsyncSession == one transaction."""

from __future__ import annotations

from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.application.ports.event_bus import EventBus
from bot.infrastructure.persistence.repositories.sa_funding_ledger import (
    SqlAlchemyFundingLedger,
)
from bot.infrastructure.persistence.repositories.sa_inversion_watermark_store import (
    SqlAlchemyInversionWatermarkStore,
)
from bot.infrastructure.persistence.repositories.sa_order_fill_repository import (
    SqlAlchemyOrderFillRepository,
)
from bot.infrastructure.persistence.repositories.sa_order_repository import (
    SqlAlchemyOrderRepository,
)
from bot.infrastructure.persistence.repositories.sa_position_repository import (
    SqlAlchemyPositionRepository,
    _AggregateTracker,
)
from bot.infrastructure.persistence.repositories.sa_trade_repository import (
    SqlAlchemyTradeRepository,
)


class SqlAlchemyUnitOfWork:
    """Transactional boundary that also dispatches domain events."""

    # Repositories as attributes to match the UnitOfWork Protocol.
    positions: SqlAlchemyPositionRepository
    trades: SqlAlchemyTradeRepository
    orders: SqlAlchemyOrderRepository
    order_fills: SqlAlchemyOrderFillRepository
    watermarks: SqlAlchemyInversionWatermarkStore
    funding_ledger: SqlAlchemyFundingLedger

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        event_bus: EventBus | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._session: AsyncSession | None = None
        self._tracker = _AggregateTracker()
        self._committed = False

    async def __aenter__(self) -> Self:
        self._session = self._session_factory()
        # Instantiate repositories bound to this session.
        self.positions = SqlAlchemyPositionRepository(self._session, tracker=self._tracker)
        self.trades = SqlAlchemyTradeRepository(self._session)
        self.orders = SqlAlchemyOrderRepository(self._session)
        self.order_fills = SqlAlchemyOrderFillRepository(self._session)
        self.watermarks = SqlAlchemyInversionWatermarkStore(self._session)
        self.funding_ledger = SqlAlchemyFundingLedger(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        assert self._session is not None
        try:
            if exc_val is not None and not self._committed:
                await self._session.rollback()
            elif not self._committed:
                # Caller forgot to commit; treat as rollback per contract.
                await self._session.rollback()
        finally:
            await self._session.close()

    async def commit(self) -> None:
        assert self._session is not None, "commit() outside of context"
        await self._session.commit()
        self._committed = True

        # Pull events from tracked aggregates and dispatch.
        tracked = self._tracker.drain()
        if not tracked or self._event_bus is None:
            return

        all_events = []
        for aggregate in tracked:
            pull = getattr(aggregate, "pull_events", None)
            if pull is None:  # pragma: no cover - protocol guard; tracked aggregates always expose pull_events
                continue
            all_events.extend(pull())
        if all_events:
            await self._event_bus.publish(all_events)

    async def rollback(self) -> None:
        assert self._session is not None, "rollback() outside of context"
        await self._session.rollback()
        # Drain tracker to discard accumulated events.
        self._tracker.drain()
