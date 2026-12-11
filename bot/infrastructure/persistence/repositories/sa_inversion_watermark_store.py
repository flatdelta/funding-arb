"""Session-scoped implementation of the InversionWatermarkStore port. Each `get`/`set` goes through the
wrapped AsyncSession - the enclosing UnitOfWork commits or rolls back these writes with everything
else.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from bot.domain.entities.position_types import PositionId
from bot.infrastructure.persistence.models.support import InversionWatermarkModel


class SqlAlchemyInversionWatermarkStore:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, position_id: PositionId) -> datetime | None:
        row = await self._s.get(InversionWatermarkModel, position_id.value)
        if row is None or row.started_at is None:
            return None
        dt = row.started_at
        if dt.tzinfo is None:  # pragma: no cover - SQLite legacy; Postgres always returns aware
            return dt.replace(tzinfo=UTC)
        return dt

    async def set(self, position_id: PositionId, at: datetime | None) -> None:
        row = await self._s.get(InversionWatermarkModel, position_id.value)

        # `at=None` means "no inversion currently observed" - represent that as
        # row absence, not row-present-with-NULL.
        if at is None:
            if row is not None:
                await self._s.delete(row)
            return

        if row is None:
            row = InversionWatermarkModel(position_id=position_id.value, started_at=at)
            self._s.add(row)
        else:
            row.started_at = at
