"""Per-trade research features recorded at entry."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal


@dataclass(frozen=True)
class EntryPhase:
    """where inside the funding window an entry landed."""

    long_interval_h: int
    short_interval_h: int
    long_to_settle_h: Decimal
    short_to_settle_h: Decimal

    @property
    def nearest_to_settle_h(self) -> Decimal:
        """Hours to the first settlement the position will be paid on - whichever leg settles sooner.
        The issue's phase definition.
        """
        return min(self.long_to_settle_h, self.short_to_settle_h)

    @property
    def coarse_to_settle_h(self) -> Decimal:
        """Hours to the next settlement of the leg with the LONGER interval - the one where a missed
        settlement is expensive.
        """
        return self.long_to_settle_h if self.long_interval_h >= self.short_interval_h else self.short_to_settle_h

    def to_settle_h(self, leg: str) -> Decimal:
        """Phase under the named policy: `nearest` (the issue's definition - the first settlement the
        position is paid on) or `coarse` (the long-interval leg).
        """
        return self.coarse_to_settle_h if leg == "coarse" else self.nearest_to_settle_h

    @classmethod
    def unknown(cls) -> EntryPhase:
        """Placeholder for trades opened without the feature recorded (older result objects, synthetic
        trades in tests).
        """
        return cls(
            long_interval_h=0,
            short_interval_h=0,
            long_to_settle_h=Decimal(0),
            short_to_settle_h=Decimal(0),
        )


def hours_to_next_settlement(now: datetime, interval_h: int) -> Decimal:
    """Hours from `now` to the next UTC-aligned settlement on an `interval_h` grid."""
    if interval_h <= 0:  # pragma: no cover - mirrors _settlement_times' guard
        return Decimal(0)
    at = now.astimezone(UTC)
    anchor = at.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_s = int((at - anchor).total_seconds())
    step_s = interval_h * 3600
    to_settle_s = (elapsed_s // step_s + 1) * step_s - elapsed_s
    return Decimal(to_settle_s) / Decimal(3600)
