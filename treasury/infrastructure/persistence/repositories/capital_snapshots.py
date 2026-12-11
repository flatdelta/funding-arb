"""CapitalSnapshotRecorder - the projection at rest."""

from __future__ import annotations

from datetime import datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from treasury.domain.capital import CapitalSnapshot
from treasury.infrastructure.persistence.models.capital_snapshot_model import CapitalSnapshotRow


log = structlog.get_logger()


class CapitalSnapshotRecorder:
    """Persists each CapitalSnapshot the registry produces."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def record(self, snapshot: CapitalSnapshot, *, at: datetime) -> None:
        if not snapshot.venues:
            return
        try:
            async with self._sf() as session:
                for v in snapshot.venues:
                    session.add(
                        CapitalSnapshotRow(
                            created_at=at,
                            venue=v.venue,
                            currency=v.currency,
                            total=v.total,
                            in_margin=v.in_margin,
                            protected_buffer=v.protected_buffer,
                            reserved=v.reserved,
                            in_flight_out=v.in_flight_out,
                            reservable=v.reservable,
                            degraded=v.degraded,
                        )
                    )
                await session.commit()
        except Exception as exc:  # pragma: no cover - telemetry must not veto planning
            log.warning("capital_snapshot_record_failed", error=repr(exc)[:200])
