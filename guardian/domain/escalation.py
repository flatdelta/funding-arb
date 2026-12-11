"""Consecutive-confirmation tracking for findings across polls."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from guardian.domain.exposure import Finding


class Transition(StrEnum):
    NEW = "new"
    CONFIRMED = "confirmed"
    REMINDER = "reminder"
    CLEARED = "cleared"


@dataclass(slots=True)
class Sighting:
    finding: Finding
    count: int
    first_seen: datetime


@dataclass(frozen=True, slots=True)
class Event:
    transition: Transition
    finding: Finding
    count: int
    first_seen: datetime


class Escalator:
    def __init__(self, *, escalate_after: int = 3, remind_every: int = 30) -> None:
        if escalate_after < 1:
            raise ValueError("escalate_after must be >= 1")
        if remind_every < 0:
            raise ValueError("remind_every must be >= 0 (0 disables reminders)")
        self._escalate_after = escalate_after
        self._remind_every = remind_every
        self._open: dict[str, Sighting] = {}

    @property
    def escalate_after(self) -> int:
        return self._escalate_after

    def observe(self, findings: Iterable[Finding], now: datetime) -> list[Event]:
        seen: dict[str, Finding] = {}
        for finding in findings:
            seen.setdefault(finding.key, finding)

        events: list[Event] = []
        for key, finding in seen.items():
            sighting = self._open.get(key)
            if sighting is None:
                sighting = Sighting(finding=finding, count=1, first_seen=now)
                self._open[key] = sighting
                events.append(Event(Transition.NEW, finding, 1, now))
                continue
            sighting.count += 1
            sighting.finding = finding  # latest detail (quantities move)
            if sighting.count == self._escalate_after:
                events.append(Event(Transition.CONFIRMED, finding, sighting.count, sighting.first_seen))
            elif (
                sighting.count > self._escalate_after
                and self._remind_every
                and (sighting.count - self._escalate_after) % self._remind_every == 0
            ):
                events.append(Event(Transition.REMINDER, finding, sighting.count, sighting.first_seen))

        for key in [k for k in self._open if k not in seen]:
            gone = self._open.pop(key)
            events.append(Event(Transition.CLEARED, gone.finding, gone.count, gone.first_seen))
        return events

    def count(self, key: str) -> int:
        sighting = self._open.get(key)
        return 0 if sighting is None else sighting.count

    def open(self) -> list[Sighting]:
        return list(self._open.values())

    def at_least(self, polls: int) -> list[Sighting]:
        """Sightings seen in ``polls`` or more consecutive polls."""
        return [s for s in self._open.values() if s.count >= polls]
