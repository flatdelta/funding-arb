"""SqlAlchemyVenueCashReader - the per-venue books, read in one round trip."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from bot.application.ports.venue_capital import VenueCash
from shared.venue_books import VENUE_CASH_SQL


_SQL = text(VENUE_CASH_SQL)


class SqlAlchemyVenueCashReader:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def per_venue(self, since: datetime) -> dict[str, VenueCash]:
        rows = (await self._s.execute(_SQL, {"since": since})).all()
        return {
            row.venue: VenueCash(
                realised_basis=Decimal(str(row.realised_basis)),
                funding=Decimal(str(row.funding)),
                fees=Decimal(str(row.fees)),
                used_margin=Decimal(str(row.used_margin)),
            )
            for row in rows
        }
