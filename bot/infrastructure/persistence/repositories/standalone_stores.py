"""Standalone store implementations for APP-scoped use cases."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.application.ports.simulated_transfers import SimulatedTransfer
from bot.application.ports.venue_capital import VenueCash
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.persistence.repositories.sa_funding_ledger import (
    SqlAlchemyFundingLedger,
)
from bot.infrastructure.persistence.repositories.sa_inversion_watermark_store import (
    SqlAlchemyInversionWatermarkStore,
)
from bot.infrastructure.persistence.repositories.sa_simulated_transfers import (
    SqlAlchemySimulatedTransferStore,
)
from bot.infrastructure.persistence.repositories.sa_venue_cash import SqlAlchemyVenueCashReader


class StandaloneWatermarkStore:
    """APP-scoped InversionWatermarkStore with per-call sessions."""

    def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
        self._sf = sf

    async def get(self, position_id: PositionId) -> datetime | None:
        async with self._sf() as session:
            store = SqlAlchemyInversionWatermarkStore(session)
            return await store.get(position_id)

    async def set(self, position_id: PositionId, at: datetime | None) -> None:
        async with self._sf() as session:
            store = SqlAlchemyInversionWatermarkStore(session)
            await store.set(position_id, at)
            await session.commit()


class StandaloneFundingLedger:
    """APP-scoped FundingLedger with per-call sessions."""

    def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
        self._sf = sf

    async def get_recorded(self, *, position_id: PositionId, exchange: Exchange) -> Money:
        async with self._sf() as session:
            ledger = SqlAlchemyFundingLedger(session)
            return await ledger.get_recorded(
                position_id=position_id,
                exchange=exchange,
            )

    async def set_recorded(
        self,
        *,
        position_id: PositionId,
        exchange: Exchange,
        amount: Money,
    ) -> None:
        async with self._sf() as session:
            ledger = SqlAlchemyFundingLedger(session)
            await ledger.set_recorded(
                position_id=position_id,
                exchange=exchange,
                amount=amount,
            )
            await session.commit()

    async def last_recorded_at(self, *, position_id: PositionId, exchange: Exchange) -> datetime | None:
        async with self._sf() as session:
            ledger = SqlAlchemyFundingLedger(session)
            return await ledger.last_recorded_at(
                position_id=position_id,
                exchange=exchange,
            )


class StandaloneVenueCashReader:
    """The per-venue books for dry_run's simulated capital, read on its own short-lived session like
    the other APP-scoped stores above.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def per_venue(self, since: datetime) -> dict[str, VenueCash]:
        async with self._sf() as session:
            return await SqlAlchemyVenueCashReader(session).per_venue(since)


class StandaloneSimulatedTransferStore:
    """Dry_run's movements, on their own short-lived session."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def record(self, transfer: SimulatedTransfer) -> bool:
        async with self._sf() as session:
            return await SqlAlchemySimulatedTransferStore(session).record(transfer)

    async def has_movements(self, request_key: str) -> bool:
        async with self._sf() as session:
            return await SqlAlchemySimulatedTransferStore(session).has_movements(request_key)

    async def settle_due(self, at: datetime) -> int:
        async with self._sf() as session:
            return await SqlAlchemySimulatedTransferStore(session).settle_due(at)

    async def net_adjustments(self, at: datetime, since: datetime | None = None) -> dict[str, Decimal]:
        async with self._sf() as session:
            return await SqlAlchemySimulatedTransferStore(session).net_adjustments(at, since)
