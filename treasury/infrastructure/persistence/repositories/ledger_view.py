"""SqlAlchemyLedgerView - the CapitalRegistry's read into the TransferLedger."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from treasury.domain.capital import LedgerPosition
from treasury.domain.transfer import TransferState
from treasury.infrastructure.persistence.models.transfer_model import TransferRow


class NullLedgerView:
    """Empty ledger - no reservations/in-flight. For observe-only runs before any transfer exists /
    before the treasury DB is wired.
    """

    async def positions(self) -> list[LedgerPosition]:
        return []


class SqlAlchemyLedgerView:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def positions(self) -> list[LedgerPosition]:
        reserved_sum = func.sum(case((TransferRow.state == TransferState.RESERVED.value, TransferRow.amount), else_=0))
        in_flight_sum = func.sum(
            case((TransferRow.state == TransferState.IN_FLIGHT.value, TransferRow.amount), else_=0)
        )
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(TransferRow.source_venue, TransferRow.currency, reserved_sum, in_flight_sum)
                    .where(TransferRow.state.in_([TransferState.RESERVED.value, TransferState.IN_FLIGHT.value]))
                    .group_by(TransferRow.source_venue, TransferRow.currency)
                    .order_by(TransferRow.source_venue, TransferRow.currency)
                )
            ).all()
        return [
            LedgerPosition(
                venue=venue,
                currency=currency,
                reserved=Decimal(str(reserved)),
                in_flight_out=Decimal(str(in_flight)),
            )
            for venue, currency, reserved, in_flight in rows
        ]
