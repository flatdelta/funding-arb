"""FundingIntentClient - bot-side adapter that talks to the treasury intake."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from treasury.contract import FundingIntent, FundingKind, FundingOutcome
from treasury.infrastructure.persistence.models import FundingIntentRow
from treasury.telemetry import current_traceparent


class FundingIntentClient:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime],
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock

    async def submit(self, intent: FundingIntent) -> None:
        async with self._session_factory() as session:
            stmt = pg_insert(FundingIntentRow).values(
                idempotency_key=intent.idempotency_key,
                dest_venue=intent.dest_venue,
                currency=intent.currency,
                amount=intent.amount,
                ref=intent.ref,
                kind="defense" if intent.kind is FundingKind.DEFENSE else "entry",
                expires_at=intent.expires_at,
                status="pending",
                # Carry the bot's active trace across the inbox so the saga's
                # request_funding span links back to it (#6).
                traceparent=current_traceparent(),
                created_at=self._clock(),
            )
            stmt = stmt.on_conflict_do_nothing(index_elements=("idempotency_key",))
            await session.execute(stmt)
            await session.commit()

    async def await_outcome(
        self, idempotency_key: str, *, poll_sec: float = 0.5, timeout_sec: float = 30.0
    ) -> FundingOutcome:
        deadline = time.monotonic() + timeout_sec
        first = True
        while True:
            row = await self._read(idempotency_key)
            if row is None:
                if first:
                    raise LookupError(f"no funding intent for {idempotency_key!r}")
                # row vanished mid-poll - treat as missing
                raise LookupError(f"funding intent {idempotency_key!r} disappeared")
            first = False
            if row.status != "pending" and row.status != "claimed":
                return FundingOutcome(
                    status=row.status,
                    reason=row.reason or "",
                    transfer_ids=tuple(row.transfer_ids or ()),
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for outcome of {idempotency_key!r}")
            await asyncio.sleep(poll_sec)

    async def _read(self, idempotency_key: str) -> FundingIntentRow | None:
        async with self._session_factory() as session:
            return (
                await session.execute(
                    select(FundingIntentRow).where(FundingIntentRow.idempotency_key == idempotency_key)
                )
            ).scalar_one_or_none()
