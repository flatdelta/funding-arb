"""Port: record what reality cost against the simulator's belief."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True, slots=True)
class LiveSnapshot:
    """A copy of the live row the moment an event arrived."""

    position_id: str
    symbol: str
    long_exchange: str
    short_exchange: str
    state: str
    opened_at: datetime | None
    created_at: datetime | None
    closed_at: datetime | None
    long_leg_quantity: Decimal | None
    long_leg_price: Decimal | None
    short_leg_quantity: Decimal | None
    short_leg_price: Decimal | None
    long_exit_price: Decimal | None
    short_exit_price: Decimal | None
    close_reason: str | None
    funding_received_usd: Decimal
    fees_paid_usd: Decimal


@dataclass(frozen=True, slots=True)
class MirrorOpenFacts:
    """What the sim knows at mirror-open time."""

    opened_at: datetime
    sim_long_entry: Decimal
    sim_short_entry: Decimal
    late: bool
    delta_notify_sec: Decimal | None


@dataclass(frozen=True, slots=True)
class MirrorCloseFacts:
    """What the sim knows at mirror-close time."""

    closed_at: datetime
    sim_long_exit: Decimal
    sim_short_exit: Decimal
    sim_funding_usd: Decimal
    sim_fees_usd: Decimal
    sim_realized_usd: Decimal
    late: bool
    delta_notify_sec: Decimal | None = None


class ComparisonRecorder(Protocol):
    async def record_open(self, live: LiveSnapshot, mirror: MirrorOpenFacts) -> None: ...

    async def record_close(self, live: LiveSnapshot, mirror: MirrorCloseFacts) -> None: ...

    async def record_skipped(self, live: LiveSnapshot) -> None: ...

    async def record_unquotable(self, live: LiveSnapshot, venue: str) -> None: ...
