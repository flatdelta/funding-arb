"""Tick scheduler: decides which collections to run on each wake-up."""

from __future__ import annotations

from datetime import UTC, datetime


class TickScheduler:
    def __init__(self, funding_interval_min: int = 15) -> None:
        self._funding_interval_min = funding_interval_min
        self._last_funding_time: datetime | None = None
        self._last_price_hour: int | None = None
        self._last_latest_prices: datetime | None = None

    def should_collect_funding(self) -> bool:
        now = datetime.now(UTC)
        if self._last_funding_time is None:
            return True
        elapsed = (now - self._last_funding_time).total_seconds()
        return elapsed >= self._funding_interval_min * 60

    def mark_funding_collected(self) -> None:
        self._last_funding_time = datetime.now(UTC)

    def should_collect_latest_prices(self, interval_sec: int) -> bool:
        """Elapsed-based, like funding - the 60s snapshot."""
        now = datetime.now(UTC)
        if self._last_latest_prices is None:
            return True
        return (now - self._last_latest_prices).total_seconds() >= interval_sec

    def mark_latest_prices_collected(self) -> None:
        self._last_latest_prices = datetime.now(UTC)

    def should_collect_prices(self) -> bool:
        current_hour = datetime.now(UTC).hour
        return self._last_price_hour != current_hour

    def mark_prices_collected(self) -> None:
        self._last_price_hour = datetime.now(UTC).hour
