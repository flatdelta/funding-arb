"""CloseFailureTracker - escalation policy for stuck position closes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from bot.application.ports.clock import Clock
from bot.domain.entities.position_types import PositionId


class FailureNoticeKind(StrEnum):
    ATTEMPT = "attempt"  # below threshold: notify as a plain per-attempt error
    ESCALATE = "escalate"  # threshold reached: one CLOSE STUCK escalation
    REMIND = "remind"  # still stuck: periodic reminder
    SILENT = "silent"  # between reminders: log only, no operator message


@dataclass(frozen=True, slots=True)
class FailureNotice:
    kind: FailureNoticeKind
    attempts: int
    first_failure_at: datetime


@dataclass(slots=True)
class _Entry:
    attempts: int
    first_failure_at: datetime
    last_notified_at: datetime


class CloseFailureTracker:
    def __init__(
        self,
        *,
        clock: Clock,
        alert_after_attempts: int = 5,
        remind_hours: float = 6.0,
    ) -> None:
        self._clock = clock
        self._alert_after = alert_after_attempts
        self._remind_every = timedelta(hours=remind_hours)
        self._entries: dict[str, _Entry] = {}

    @property
    def alert_after_attempts(self) -> int:
        return self._alert_after

    @property
    def remind_hours(self) -> float:
        return self._remind_every.total_seconds() / 3600

    def record_failure(self, position_id: PositionId) -> FailureNotice:
        """Register one failed close attempt and say how to report it."""
        now = self._clock.now()
        entry = self._entries.get(position_id.value)
        if entry is None:
            entry = _Entry(attempts=0, first_failure_at=now, last_notified_at=now)
            self._entries[position_id.value] = entry
        entry.attempts += 1

        if entry.attempts < self._alert_after:
            entry.last_notified_at = now
            kind = FailureNoticeKind.ATTEMPT
        elif entry.attempts == self._alert_after:
            entry.last_notified_at = now
            kind = FailureNoticeKind.ESCALATE
        elif now - entry.last_notified_at >= self._remind_every:
            entry.last_notified_at = now
            kind = FailureNoticeKind.REMIND
        else:
            kind = FailureNoticeKind.SILENT
        return FailureNotice(kind=kind, attempts=entry.attempts, first_failure_at=entry.first_failure_at)

    def record_success(self, position_id: PositionId) -> int | None:
        """Clear the counter on a successful close."""
        entry = self._entries.pop(position_id.value, None)
        if entry is not None and entry.attempts >= self._alert_after:
            return entry.attempts
        return None

    def forget(self, position_id: PositionId) -> None:
        """Drop tracking without a recovery notice - the position vanished or is no longer open (closed
        by other means, e.g. manually).
        """
        self._entries.pop(position_id.value, None)
