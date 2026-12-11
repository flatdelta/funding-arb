"""Subscribe to domain events (PositionOpened, PositionClosed, FundingAccrued) and handle cross-cutting
concerns - currently limited to structured logging.
"""

from __future__ import annotations

import structlog

from bot.application.ports.notifier import Notifier
from bot.domain.events.base import DomainEvent
from bot.domain.events.position_events import (
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)


logger = structlog.get_logger("bot.events")


class LoggingSubscriber:
    """Logs all domain events via structlog."""

    async def handle(self, event: DomainEvent) -> None:
        if isinstance(event, PositionOpened):
            logger.info(
                "event_position_opened",
                symbol=str(event.symbol),
                pair=f"{event.pair.long_exchange}/{event.pair.short_exchange}",
                long_price=str(event.long_entry_price),
                short_price=str(event.short_entry_price),
            )
        elif isinstance(event, PositionClosed):
            logger.info(
                "event_position_closed",
                symbol=str(event.symbol),
                reason=event.reason,
                basis_pnl=str(event.basis_pnl.amount),
                funding=str(event.funding_received.amount),
                fees=str(event.fees_paid.amount),
                realized_pnl=str(event.realized_pnl.amount),
            )
        elif isinstance(
            event, FundingAccrued
        ):  # pragma: no cover - else-branch fall-through (no other event types today)
            logger.debug(
                "event_funding_accrued",
                symbol=str(event.symbol),
                exchange=event.exchange,
                amount=str(event.amount.amount),
            )


class TelegramEventSubscriber:
    """No-op subscriber retained to keep existing DI wiring valid."""

    def __init__(self, notifier: Notifier) -> None:
        # Accept notifier for backwards-compatible construction; it's unused.
        self._notifier = notifier

    async def handle(self, event: DomainEvent) -> None:
        return None
