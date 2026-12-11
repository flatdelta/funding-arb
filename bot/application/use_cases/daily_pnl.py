"""Sums realized_pnl across trades closed since today's UTC midnight. Fed into KillSwitch so the bot
stops opening new positions after hitting a configured daily-loss threshold.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.domain.value_objects.money import Money


logger = get_logger()


def utc_midnight_for(now: datetime) -> datetime:
    """00:00 UTC of the day containing `now`."""
    naive_day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return naive_day


class DailyPnLTracker:
    def __init__(
        self,
        *,
        uow_factory: Callable[..., Any],  # () -> UnitOfWork
        clock: Clock,
        day_rollover_hour_utc: int = 0,
    ) -> None:
        if not 0 <= day_rollover_hour_utc < 24:
            raise ValueError(f"day_rollover_hour_utc must be in [0,24), got {day_rollover_hour_utc}")
        self._uow_factory = uow_factory
        self._clock = clock
        self._rollover_hour = day_rollover_hour_utc

    async def pnl_today(self) -> Money:
        """Sum of realized_pnl across trades closed since today's rollover boundary (default UTC
        midnight).
        """
        since = self._today_boundary()
        async with self._uow_factory() as uow:
            trades = await uow.trades.list_since(since)
        total = Decimal(0)
        for trade in trades:
            total += trade.realized_pnl.amount
        pnl = Money(total)
        logger.debug(
            "daily_pnl_computed",
            since=since.isoformat(),
            trade_count=len(trades),
            pnl=str(pnl.amount),
        )
        return pnl

    def _today_boundary(self) -> datetime:
        now = self._clock.now()
        if self._rollover_hour == 0:
            return utc_midnight_for(now)
        shifted = now.astimezone(UTC) - timedelta(hours=self._rollover_hour)
        midnight_shifted = utc_midnight_for(shifted)
        return midnight_shifted + timedelta(hours=self._rollover_hour)
