"""Per-source error counters with rolling windows up to 7 days."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from data_daemon.domain.error_categories import ErrorCategory


_MINUTES = 60
_HOURS = 168  # 7 days


# Mapping from human-readable label to seconds, kept here so the heartbeat
# writer and the API stay in sync without re-encoding the math twice.
WINDOW_SECONDS: dict[str, int] = {
    "1h": 3600,
    "4h": 4 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
}


def _zero_slot() -> dict[str, int]:
    return {c.value: 0 for c in ErrorCategory}


class ErrorCounters:
    def __init__(self, sources: Iterable[str]) -> None:
        sources_list = list(sources)
        self._minute_slots: dict[str, deque[dict[str, int]]] = {
            s: deque((_zero_slot() for _ in range(_MINUTES)), maxlen=_MINUTES) for s in sources_list
        }
        self._hour_slots: dict[str, deque[dict[str, int]]] = {
            s: deque((_zero_slot() for _ in range(_HOURS)), maxlen=_HOURS) for s in sources_list
        }
        self._current_minute: int | None = None
        self._current_hour: int | None = None

    def bump(self, source: str, category: ErrorCategory, *, now: datetime | None = None) -> None:
        if source not in self._minute_slots:
            return
        anchor = now if now is not None else datetime.now(UTC)
        self._roll(anchor)
        self._minute_slots[source][-1][category.value] += 1
        self._hour_slots[source][-1][category.value] += 1

    def snapshot(self, *, now: datetime | None = None) -> dict[str, dict[str, int]]:
        """Legacy 1 h snapshot - kept verbatim for the original heartbeat field."""
        anchor = now if now is not None else datetime.now(UTC)
        self._roll(anchor)
        return {source: _sum_slots(slots) for source, slots in self._minute_slots.items()}

    def snapshot_window(self, window_seconds: int, *, now: datetime | None = None) -> dict[str, dict[str, int]]:
        """Sum errors over the trailing ``window_seconds``."""
        anchor = now if now is not None else datetime.now(UTC)
        self._roll(anchor)
        if window_seconds <= 3600:
            slots_to_sum = max(1, min(_MINUTES, (window_seconds + 59) // 60))
            return {
                source: _sum_slots(_take_last(slots, slots_to_sum)) for source, slots in self._minute_slots.items()
            }
        slots_to_sum = max(1, min(_HOURS, (window_seconds + 3599) // 3600))
        return {source: _sum_slots(_take_last(slots, slots_to_sum)) for source, slots in self._hour_slots.items()}

    def snapshot_all_windows(self, *, now: datetime | None = None) -> dict[str, dict[str, dict[str, int]]]:
        """Pre-compute every named window for the heartbeat writer."""
        return {label: self.snapshot_window(seconds, now=now) for label, seconds in WINDOW_SECONDS.items()}

    def _roll(self, now: datetime) -> None:
        # Day-of-year minute for monotonic step calculation across midnight.
        minute = now.minute + now.hour * 60 + now.timetuple().tm_yday * 60 * 24
        hour = now.hour + now.timetuple().tm_yday * 24

        if self._current_minute is None:
            self._current_minute = minute
        else:
            steps = minute - self._current_minute
            if steps > 0:
                for _ in range(min(steps, _MINUTES)):
                    for slots in self._minute_slots.values():
                        slots.append(_zero_slot())
                self._current_minute = minute

        if self._current_hour is None:
            self._current_hour = hour
        else:
            steps = hour - self._current_hour
            if steps > 0:
                for _ in range(min(steps, _HOURS)):
                    for slots in self._hour_slots.values():
                        slots.append(_zero_slot())
                self._current_hour = hour


def _sum_slots(slots: Iterable[dict[str, int]]) -> dict[str, int]:
    out = _zero_slot()
    for slot in slots:
        for category, count in slot.items():
            if category in out:  # pragma: no cover - category-membership guard against drift
                out[category] += count
    return out


def _take_last(slots: deque[dict[str, int]], n: int) -> Iterator[dict[str, int]]:
    """Yield the last ``n`` items of a deque without copying the whole structure."""
    if n >= len(slots):
        yield from slots
        return
    start = len(slots) - n
    for i, slot in enumerate(slots):
        if i >= start:
            yield slot


# Exception -> category mapping


def categorize_exception(exc: BaseException) -> ErrorCategory:
    import asyncio

    if isinstance(exc, asyncio.TimeoutError | TimeoutError):
        return ErrorCategory.TIMEOUT

    try:
        import ccxt

        if isinstance(exc, ccxt.RateLimitExceeded | ccxt.DDoSProtection):
            return ErrorCategory.RATE_LIMIT
        if isinstance(exc, ccxt.RequestTimeout):
            return ErrorCategory.TIMEOUT
    except ImportError:  # pragma: no cover - ccxt unavailable in test sandbox guard
        pass

    # Some venues report throttling as a plain ExchangeError whose *message*
    # carries rate-limit language rather than a typed RateLimitExceeded - e.g.
    # mexc code 510 "Requests are too frequent". Match the phrasing so the
    # dashboard attributes these to the rate-limit bucket, not the generic one.
    text = str(exc).lower()
    if "too frequent" in text or "too many requests" in text or "rate limit" in text:
        return ErrorCategory.RATE_LIMIT

    if isinstance(exc, ValueError | KeyError | TypeError):
        return ErrorCategory.VALIDATION  # pragma: no cover - VALIDATION-bucket return

    return ErrorCategory.GENERIC  # pragma: no cover - generic-bucket fallback
