"""InMemoryEventBus - dispatches domain events to registered async handlers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from structlog import get_logger

from bot.domain.events.base import DomainEvent


logger = get_logger()

Handler = Callable[[DomainEvent], Any]  # may return a coroutine


class InMemoryEventBus:
    def __init__(self) -> None:
        self._handlers: dict[type[DomainEvent], list[Handler]] = defaultdict(list)

    def subscribe(self, event_type: type[DomainEvent], handler: Handler) -> None:
        """Register `handler` to be called for events of `event_type`."""
        self._handlers[event_type].append(handler)

    async def publish(self, events: Iterable[DomainEvent]) -> None:
        for event in events:
            handlers = self._handlers.get(type(event), [])
            for handler in handlers:
                try:
                    result = handler(event)
                    # Support both sync and async handlers.
                    if hasattr(result, "__await__"):
                        await result
                except Exception:
                    logger.exception(
                        "event handler %s raised for %s",
                        handler.__qualname__,
                        type(event).__name__,
                    )
