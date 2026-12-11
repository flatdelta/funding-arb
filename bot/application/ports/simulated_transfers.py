"""dry_run's money in motion, made durable."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


IN_FLIGHT = "in_flight"
SETTLED = "settled"


@dataclass(frozen=True, slots=True)
class SimulatedTransfer:
    """One planned movement. `sent` leaves the source at `planned_at`; `delivered` reaches the
    destination at `arrives_at`.
    """

    idempotency_key: str
    source_venue: str
    dest_venue: str
    currency: str
    sent: Decimal
    delivered: Decimal
    hops: int
    planned_at: datetime
    arrives_at: datetime
    symbol: str | None = None


class SimulatedTransferStore(Protocol):
    async def record(self, transfer: SimulatedTransfer) -> bool:
        """Persist a planned movement. False when the key already exists - the bot's idempotency
        contract, honoured across restarts.
        """
        ...

    async def has_movements(self, request_key: str) -> bool:
        """True when this funding request has already moved money."""
        ...

    async def settle_due(self, at: datetime) -> int:
        """Mark everything that has arrived by `at` as settled."""
        ...

    async def net_adjustments(self, at: datetime, since: datetime | None = None) -> dict[str, Decimal]:
        """Per-venue effect of every movement: the source is out its whole `sent` from the moment it
        was planned, the destination is up its `delivered` only once the transfer has arrived. With
        `since`, only movements planned at or after it count -- the books' capital epoch, before
        which every transfer is already inside the seed.
        """
        ...
