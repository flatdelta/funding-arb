"""A snapshot of historical funding-rate statistics for a given (symbol, long_exchange, short_exchange)
triple, as-of a particular moment in time. Immutable: once created, never mutated; the scoring layer
reads and produces a new `ScoredOpportunity` from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.errors import InvalidQuantityError
from bot.domain.value_objects.money import Price
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import ExchangePair, Symbol


@dataclass(frozen=True, slots=True)
class PairStats:
    """Historical and current statistics for one hedged pair opportunity."""

    symbol: Symbol
    pair: ExchangePair

    # Current market snapshot
    current_spread: Spread
    long_price: Price
    short_price: Price

    # Rolling statistics (computed by RatePersistenceService)
    avg_spread_apr_3d: AnnualRate
    avg_spread_apr_7d: AnnualRate
    stability_3d: Ratio
    stability_7d: Ratio

    # Rate-dynamics metrics
    streak_hours: Decimal  # current consecutive-positive-spread duration
    max_negative_streak_h: Decimal
    spread_decay_4h: Ratio  # how much the spread has decayed from peak

    # Sample quality
    total_samples: int
    data_hours: Decimal  # actual timespan covered by samples

    # Computed entry cost
    entry_basis: SlippagePct  # (short_price - long_price) / mid

    # Liquidity assessment, provided by a liquidity-checking service
    liquidity_score: Ratio

    # Estimated taker cost of crossing each leg's book, in bps of mid (static
    # table or measured book, see `entry_cost`). The pessimistic basis above
    # already charges it once for the entry; the scorer charges it again for
    # the exit when `ScoringConfig.exit_cost_enabled`.
    long_crossing_bps: Decimal = Decimal(0)
    short_crossing_bps: Decimal = Decimal(0)

    @property
    def crossing_cost(self) -> Decimal:
        """Both legs' crossing cost as a fraction of notional."""
        return (self.long_crossing_bps + self.short_crossing_bps) / Decimal(10000)

    def __post_init__(self) -> None:  # pragma: no cover - validation guards; invariants enforced at every call site
        if self.total_samples < 0:
            raise InvalidQuantityError(f"total_samples must be >= 0, got {self.total_samples}")
        if self.streak_hours < 0:
            raise InvalidQuantityError(f"streak_hours must be >= 0, got {self.streak_hours}")
        if self.max_negative_streak_h < 0:
            raise InvalidQuantityError(f"max_negative_streak_h must be >= 0, got {self.max_negative_streak_h}")
        if self.data_hours < 0:
            raise InvalidQuantityError(f"data_hours must be >= 0, got {self.data_hours}")
