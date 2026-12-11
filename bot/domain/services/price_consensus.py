"""Is a leg's price the market's, or just that venue's?"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


# A leg further than this from the reference median is not a market move - it
# is that venue disagreeing with everyone else. 0.20 sits far above normal
# cross-venue basis (tens of bps, and our own entry gate refuses pairs above
# 0.5%) and far below the 102% seen on gate, so it separates the two
# populations without needing calibration.
DEFAULT_MAX_DEVIATION = Decimal("0.20")

# Two independent references minimum. One can itself be the broken venue, and a
# median of one is not a consensus.
MIN_REFERENCES = 2


@dataclass(frozen=True, slots=True)
class ConsensusVerdict:
    """What the other venues say about this price."""

    # None when there was not enough evidence to judge - not a pass. Callers
    # must treat "no verdict" as "carry on as before", never as "the price is
    # fine".
    reference_count: int
    median: Decimal | None
    deviation: Decimal | None

    @property
    def judged(self) -> bool:
        return self.median is not None and self.deviation is not None

    def is_outlier(self, *, max_deviation: Decimal = DEFAULT_MAX_DEVIATION) -> bool:
        """True only on positive evidence that this price disagrees."""
        return self.deviation is not None and self.deviation > max_deviation


def median_of(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def judge_price(price: Decimal, references: list[Decimal]) -> ConsensusVerdict:
    """How far ``price`` sits from the median of ``references``."""
    usable = [r for r in references if r > 0]
    if price <= 0 or len(usable) < MIN_REFERENCES:
        return ConsensusVerdict(reference_count=len(usable), median=None, deviation=None)
    med = median_of(usable)
    if med is None or med <= 0:  # pragma: no cover - guarded by the usable filter above
        return ConsensusVerdict(reference_count=len(usable), median=None, deviation=None)
    return ConsensusVerdict(
        reference_count=len(usable),
        median=med,
        deviation=abs(price - med) / med,
    )
