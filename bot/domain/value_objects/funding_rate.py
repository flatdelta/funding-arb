"""the core VO of the system. Structurally prevents the entire class of bugs around funding interval
mismatches.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from bot.domain.errors import InvalidFundingIntervalError
from bot.domain.value_objects.percentages import AnnualRate
from shared.funding_math import apr_from_rate_8h


# Supported native intervals on the venues we use.
_SUPPORTED_INTERVALS: Final[frozenset[int]] = frozenset({1, 2, 4, 8, 12, 24})


@dataclass(frozen=True, slots=True)
class FundingRate:
    """A funding rate quoted in its native interval."""

    raw: Decimal
    interval_hours: int

    def __post_init__(self) -> None:
        if not isinstance(self.raw, Decimal):  # pragma: no cover - type guard; callers always pass Decimal
            raise InvalidFundingIntervalError(self.interval_hours)
        if self.raw.is_nan() or self.raw.is_infinite():
            raise InvalidFundingIntervalError(self.interval_hours)
        if self.interval_hours not in _SUPPORTED_INTERVALS:
            raise InvalidFundingIntervalError(self.interval_hours)

    # factories

    @classmethod
    def zero(cls, interval_hours: int) -> FundingRate:
        return cls(Decimal(0), interval_hours)

    @classmethod
    def of_raw(cls, raw: Decimal | int | str, *, interval_hours: int) -> FundingRate:
        return cls(Decimal(raw), interval_hours)

    # normalized views

    @property
    def hourly(self) -> Decimal:
        """Rate normalized to one hour."""
        return self.raw / Decimal(self.interval_hours)

    @property
    def rate_8h(self) -> Decimal:
        """Rate normalized to an 8-hour period. Used widely as a comparable unit."""
        return self.hourly * Decimal(8)

    @property
    def apr(self) -> AnnualRate:
        """Annualized percentage rate, using the 8h-equivalent x 1095."""
        return AnnualRate(apr_from_rate_8h(self.rate_8h))

    # comparisons (via hourly normalization)

    def is_larger_than(self, other: FundingRate) -> bool:
        """True iff this rate yields more per hour than `other`."""
        return self.hourly > other.hourly

    def __str__(self) -> str:  # pragma: no cover - debug repr
        return f"FundingRate(raw={self.raw}, iv={self.interval_hours}h, apr={self.apr})"
