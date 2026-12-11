"""Ports of the exposure guardian. Adapters live in ``guardian.infrastructure``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from guardian.domain.churn import OpenLegFill
from guardian.domain.exposure import BookRead, VenueRead
from guardian.domain.flatten import FlattenOrder


Clock = Callable[[], datetime]


class PositionSource(Protocol):
    async def read(self, venue: str) -> VenueRead:
        """Positions on one venue. Raising is allowed; the use case turns it into ``ok=False``."""
        ...


class BookReader(Protocol):
    async def open_legs(self) -> BookRead:
        """Legs of every OPEN position. Raising is allowed; the use case turns it into ``ok=False``."""
        ...

    async def open_leg_fills(self, *, since: datetime) -> tuple[OpenLegFill, ...]:
        """Filled open-leg orders created since ``since``, joined to their position's state."""
        ...


class Notifier(Protocol):
    async def send(self, *, severity: str, message: str) -> None:
        """``severity`` is one of ``info`` / ``warning`` / ``error``."""
        ...


class HaltSwitch(Protocol):
    """The bot's entry kill-switch, shared through the filesystem."""

    def ensure(self, reason: str) -> bool:
        """Make sure entries are halted. Returns True when this call changed the state."""
        ...

    def release(self) -> bool:
        """Lift the guardian's own halt, if any. Returns True when this call changed the state."""
        ...

    def owned(self) -> bool:
        """True when the halt currently in place was written by the guardian."""
        ...


@dataclass(frozen=True, slots=True)
class FlattenResult:
    status: str  # filled | partially_filled | rejected | failed
    filled_qty: Decimal
    error: str | None = None


class Flattener(Protocol):
    async def flatten(self, order: FlattenOrder) -> FlattenResult:
        """Send one reduce-only market order. Raising is allowed."""
        ...
