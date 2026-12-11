"""Resolves fee schedules per-exchange. Kept as a port (rather than passing fee dicts around) so
swapping fee sources (static config vs live exchange fee queries) is a one-line change.
"""

from __future__ import annotations

from typing import Protocol

from bot.domain.services.config import FeeSchedule
from bot.domain.value_objects.symbol import Exchange


class FeeProvider(Protocol):
    def get_fees(self, exchange: Exchange) -> FeeSchedule:
        """Return the fee schedule for a given exchange."""
        ...
