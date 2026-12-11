"""Domain events accumulated by aggregates are pulled by use cases and published through this bus after
a successful UnitOfWork commit. Handlers (notifiers, loggers, analytics) subscribe out of band.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from bot.domain.events.base import DomainEvent


class EventBus(Protocol):
    async def publish(self, events: Iterable[DomainEvent]) -> None:
        """Publish a batch of events. Order within the batch is preserved."""
        ...
