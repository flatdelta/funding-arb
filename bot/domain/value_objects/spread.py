"""A spread is the per-hour yield of a hedged position. Given:
long_rate:  funding rate we PAY on the long leg
short_rate: funding rate we RECEIVE on the short leg
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import AnnualRate
from shared.funding_math import apr_from_rate_8h


@dataclass(frozen=True, slots=True)
class Spread:
    """The per-hour funding differential on a hedged long/short position."""

    long_rate: FundingRate
    short_rate: FundingRate

    # accessors

    @property
    def hourly(self) -> Decimal:
        """Per-hour spread yield (short_rate - long_rate, normalized to 1h)."""
        return self.short_rate.hourly - self.long_rate.hourly

    @property
    def rate_8h(self) -> Decimal:
        return self.hourly * Decimal(8)

    @property
    def apr(self) -> AnnualRate:
        return AnnualRate(apr_from_rate_8h(self.rate_8h))

    @property
    def is_positive(self) -> bool:
        """True iff the spread yields non-negative income to the position."""
        return self.hourly >= 0

    # combination

    def invert(self) -> Spread:
        """Return the spread viewed from the opposite side of the hedge."""
        return Spread(long_rate=self.short_rate, short_rate=self.long_rate)

    def __str__(self) -> str:  # pragma: no cover - debug repr
        return f"Spread(apr={self.apr}, hourly={self.hourly:.8f})"
