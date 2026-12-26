"""What the data daemon has collected from each venue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


# The daemon samples funding every 15 minutes. A rate that missed three cycles
# belongs to a delisted market or a venue that stopped answering.
MAX_RATE_AGE = timedelta(minutes=45)


@dataclass(frozen=True, slots=True)
class VenueCoverage:
    exchange: str
    is_dex: bool
    # Markets with a current rate.
    markets: int
    # Of those, the ones that also have a current price.
    priced: int
    # Markets seen in the window whose rate is older than ``MAX_RATE_AGE``.
    stopped: int
    last_sample: datetime
    # Age of the oldest rate in the window.
    history_hours: float
