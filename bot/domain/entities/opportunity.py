"""Output of CompositeScorer: a PairStats snapshot plus the scorer's verdict. Ranking and filtering in
the application layer operate on these.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.entities.pair_stats import PairStats
from bot.domain.errors import InvalidQuantityError
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import ExchangePair, Symbol


@dataclass(frozen=True, slots=True)
class ScoredOpportunity:
    """A scored hedging opportunity."""

    stats: PairStats

    # Composite score (weighted sum of components, clamped to [0, 1])
    score: Ratio

    # Per-component breakdown (all Ratios in [0, 1])
    persistence_score: Ratio
    breakeven_score: Ratio
    magnitude_score: Ratio
    streak_score: Ratio
    entry_penalty: Ratio  # higher penalty = worse entry

    # Derived quantities (not scores, but useful for decisions and logs)
    breakeven_hours: Decimal  # hours to recover entry cost + fees
    expected_daily_funding: Money  # at current spread, assuming notional==1 unit

    # The candidate's expected value in USD at the scored notional, over the
    # scorer's own horizon (`breakeven_max_hours`). Printed per candidate;
    # `ev_net_usd` is what a treasury top-up has to be cheaper than.
    ev_horizon_hours: Decimal = Decimal(0)
    ev_funding_usd: Decimal = Decimal(0)  # 3d-average spread over the horizon
    ev_fees_usd: Decimal = Decimal(0)  # round-trip taker fees, both legs
    ev_entry_usd: Decimal = Decimal(0)  # adverse pessimistic basis: dislocation + entry crossing
    ev_exit_usd: Decimal = Decimal(0)  # crossing both books again on the way out

    def __post_init__(self) -> None:
        if self.breakeven_hours < 0:
            raise InvalidQuantityError(f"breakeven_hours must be >= 0, got {self.breakeven_hours}")

    @property
    def ev_net_usd(self) -> Decimal:
        return self.ev_funding_usd - self.ev_fees_usd - self.ev_entry_usd - self.ev_exit_usd

    # Convenience passthroughs

    @property
    def symbol(self) -> Symbol:
        return self.stats.symbol

    @property
    def pair(self) -> ExchangePair:
        return self.stats.pair
