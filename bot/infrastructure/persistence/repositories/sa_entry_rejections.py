"""StandaloneEntryRejectionRecorder - per-call-session writer for refusals."""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.application.ports.entry_rejection_recorder import EntryRejection
from bot.infrastructure.persistence.models.entry_rejection_model import EntryRejectionModel


log = structlog.get_logger()


class StandaloneEntryRejectionRecorder:
    """Implements EntryRejectionRecorder with per-call sessions."""

    def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
        self._sf = sf

    async def record(self, rejection: EntryRejection) -> None:
        try:
            async with self._sf() as session:
                session.add(
                    EntryRejectionModel(
                        id=uuid.uuid4().hex,
                        created_at=rejection.occurred_at,
                        symbol=rejection.symbol,
                        long_exchange=rejection.long_exchange,
                        short_exchange=rejection.short_exchange,
                        rejection=rejection.rejection[:48],
                        detail=(rejection.detail or None) and rejection.detail[:512],
                        score=rejection.score,
                        scored_basis=rejection.scored_basis,
                    )
                )
                await session.commit()
        except Exception as exc:  # pragma: no cover - telemetry must not veto opens
            log.warning("entry_rejection_record_failed", symbol=rejection.symbol, error=repr(exc)[:200])
