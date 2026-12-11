"""RateSeries - a time-sorted sequence of funding-rate observations."""

from __future__ import annotations

import bisect
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class RateSample:
    """One observation of a funding rate at a point in time."""

    timestamp: datetime
    rate: FundingRate


@dataclass(frozen=True, slots=True)
class RateSeries:
    """Time-sorted series of rate samples for (symbol, exchange)."""

    symbol: Symbol
    exchange: Exchange
    samples: tuple[RateSample, ...]

    # Precomputed parallel arrays for bisect (set in __post_init__)
    _timestamps: tuple[datetime, ...] = field(init=False, compare=False)
    _hourly_rates: tuple[Decimal, ...] = field(init=False, compare=False)
    _ts_ns: Any = field(init=False, compare=False, default=None)
    _hourly_f64: Any = field(init=False, compare=False, default=None)

    def __post_init__(self) -> None:
        # Verify sorted order
        for i in range(1, len(self.samples)):
            if self.samples[i].timestamp < self.samples[i - 1].timestamp:
                raise ValueError(f"RateSeries {self.symbol}:{self.exchange} must be sorted by timestamp")
        object.__setattr__(self, "_timestamps", tuple(s.timestamp for s in self.samples))
        object.__setattr__(
            self,
            "_hourly_rates",
            tuple(s.rate.hourly for s in self.samples),
        )

    # Factories

    @classmethod
    def from_iterable(
        cls,
        *,
        symbol: Symbol,
        exchange: Exchange,
        samples: Iterable[RateSample],
    ) -> RateSeries:
        """Sort samples by timestamp and return a new series."""
        sorted_samples = tuple(sorted(samples, key=lambda s: s.timestamp))
        return cls(symbol=symbol, exchange=exchange, samples=sorted_samples)

    @classmethod
    def _from_sorted_unchecked(
        cls,
        *,
        symbol: Symbol,
        exchange: Exchange,
        samples: tuple[RateSample, ...],
        timestamps: tuple[datetime, ...],
        hourly_rates: tuple[Decimal, ...],
        ts_ns: Any = None,
        hourly_f64: Any = None,
    ) -> RateSeries:
        """Hot-path factory: skip __post_init__'s O(n) sort verification and re-extraction of parallel
        arrays. Caller must guarantee `samples` is already sorted by timestamp and that the parallel
        arrays match.
        """
        # Bypass __init__ entirely - we set every field via object.__setattr__,
        # the only way around frozen=True. Pydantic-style trick.
        obj = cls.__new__(cls)
        object.__setattr__(obj, "symbol", symbol)
        object.__setattr__(obj, "exchange", exchange)
        object.__setattr__(obj, "samples", samples)
        object.__setattr__(obj, "_timestamps", timestamps)
        object.__setattr__(obj, "_hourly_rates", hourly_rates)
        object.__setattr__(obj, "_ts_ns", ts_ns)
        object.__setattr__(obj, "_hourly_f64", hourly_f64)
        return obj

    @classmethod
    def empty(cls, *, symbol: Symbol, exchange: Exchange) -> RateSeries:
        return cls(symbol=symbol, exchange=exchange, samples=())

    # Queries

    def __len__(self) -> int:
        return len(self.samples)

    @property
    def is_empty(self) -> bool:
        return len(self.samples) == 0

    def nearest_within(
        self,
        ts: datetime,
        *,
        tolerance_hours: int = 2,
    ) -> RateSample | None:
        """Return the sample with timestamp closest to `ts`, as long as it falls within
        `tolerance_hours` of `ts`. Returns None if none qualifies.
        """
        if not self.samples:
            return None
        idx = bisect.bisect_left(self._timestamps, ts)
        candidates = [self.samples[ci] for ci in (idx - 1, idx) if 0 <= ci < len(self.samples)]
        if not candidates:  # pragma: no cover - empty-candidates guard; first `if not self.samples` already returned
            return None

        best = min(candidates, key=lambda s: abs(s.timestamp - ts))
        tolerance = Decimal(tolerance_hours) * Decimal(3600)
        if abs((best.timestamp - ts).total_seconds()) > tolerance:
            return None
        return best

    def in_range(self, *, start: datetime, end: datetime) -> tuple[RateSample, ...]:
        """Return samples with start <= timestamp <= end (inclusive both ends)."""
        lo = bisect.bisect_left(self._timestamps, start)
        hi = bisect.bisect_right(self._timestamps, end)
        return self.samples[lo:hi]
