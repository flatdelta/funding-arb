"""Port: is a venue's market list currently trustworthy for NEW entries?"""

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Exchange


class MarketStabilityChecker(Protocol):
    def is_unstable(self, exchange: Exchange) -> bool: ...
