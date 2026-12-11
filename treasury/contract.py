"""Treasury's public contract for external consumers (the trading bot)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Protocol


class FundingKind(Enum):
    ENTRY = "entry"
    DEFENSE = "defense"


@dataclass(frozen=True, slots=True)
class FundingIntent:
    idempotency_key: str
    dest_venue: str
    currency: str
    amount: Decimal
    ref: str = ""
    kind: FundingKind = FundingKind.ENTRY
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FundingOutcome:
    status: str  # fulfilled | rejected | expired
    reason: str = ""
    transfer_ids: tuple[str, ...] = field(default_factory=tuple)


class FundingIntentSubmitter(Protocol):
    """The single operation the bot needs: enqueue a funding intent."""

    async def submit(self, intent: FundingIntent) -> None: ...


def build_funding_intent_client(*, db_url: str, clock: Callable[[], datetime]) -> FundingIntentSubmitter:
    """Construct the concrete DB-backed funding-intent client."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from treasury.infrastructure.persistence.database import build_session_factory
    from treasury.infrastructure.rail.funding_intent_client import FundingIntentClient

    engine = create_async_engine(db_url, pool_pre_ping=True, pool_recycle=1800)
    return FundingIntentClient(session_factory=build_session_factory(engine), clock=clock)
