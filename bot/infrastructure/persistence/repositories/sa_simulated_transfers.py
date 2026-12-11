"""SqlAlchemySimulatedTransferStore - dry_run's movements."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.application.ports.simulated_transfers import IN_FLIGHT, SETTLED, SimulatedTransfer
from bot.infrastructure.persistence.models.simulated_transfer_model import SimulatedTransferModel
from shared.venue_books import MOVEMENT_ADJUSTMENTS_SINCE_SQL, MOVEMENT_ADJUSTMENTS_SQL


_ADJUSTMENTS_SQL = text(MOVEMENT_ADJUSTMENTS_SQL)
_ADJUSTMENTS_SINCE_SQL = text(MOVEMENT_ADJUSTMENTS_SINCE_SQL)


class SqlAlchemySimulatedTransferStore:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def has_movements(self, request_key: str) -> bool:
        # Leg rows are keyed ``<request_key>:<i>`` and leg 0 is always written
        # first, so those two spellings answer the question exactly.
        existing = await self._s.scalar(
            select(SimulatedTransferModel.id)
            .where(SimulatedTransferModel.idempotency_key.in_((request_key, f"{request_key}:0")))
            .limit(1)
        )
        return existing is not None

    async def record(self, transfer: SimulatedTransfer) -> bool:
        existing = await self._s.scalar(
            select(SimulatedTransferModel.id).where(SimulatedTransferModel.idempotency_key == transfer.idempotency_key)
        )
        if existing is not None:
            return False
        self._s.add(
            SimulatedTransferModel(
                id=str(uuid.uuid4()),
                idempotency_key=transfer.idempotency_key,
                source_venue=transfer.source_venue,
                dest_venue=transfer.dest_venue,
                currency=transfer.currency,
                sent_usd=transfer.sent,
                delivered_usd=transfer.delivered,
                hops=transfer.hops,
                state=IN_FLIGHT,
                planned_at=transfer.planned_at,
                arrives_at=transfer.arrives_at,
                symbol=transfer.symbol,
            )
        )
        try:
            await self._s.commit()
        except IntegrityError:  # pragma: no cover - lost race on the unique key
            await self._s.rollback()
            return False
        return True

    async def settle_due(self, at: datetime) -> int:
        result = await self._s.execute(
            update(SimulatedTransferModel)
            .where(SimulatedTransferModel.state == IN_FLIGHT, SimulatedTransferModel.arrives_at <= at)
            .values(state=SETTLED, settled_at=at)
        )
        await self._s.commit()
        return int(getattr(result, "rowcount", 0) or 0)

    async def net_adjustments(self, at: datetime, since: datetime | None = None) -> dict[str, Decimal]:
        if since is None:
            rows = (await self._s.execute(_ADJUSTMENTS_SQL, {"at": at})).all()
        else:
            rows = (await self._s.execute(_ADJUSTMENTS_SINCE_SQL, {"at": at, "since": since})).all()
        return {row.venue: Decimal(str(row.delta)) for row in rows}
