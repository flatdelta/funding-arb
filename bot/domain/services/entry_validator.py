"""Last-line sanity checks before a use-case sends open orders. Cheap and pure; expensive liquidity
checks live outside the domain (infrastructure).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.services.config import FilterConfig
from bot.domain.value_objects.percentages import Ratio, SlippagePct


class RejectionReason(StrEnum):
    SCORE_TOO_LOW = "score_too_low"
    LIQUIDITY_TOO_LOW = "liquidity_too_low"
    ENTRY_BASIS_WORSE_THAN_EXPECTED = "entry_basis_worse_than_expected"
    SPREAD_TOO_SHALLOW = "spread_too_shallow"
    DUPLICATE_SYMBOL = "duplicate_symbol"
    MAX_POSITIONS_REACHED = "max_positions_reached"
    VOLATILITY_TOO_HIGH = "volatility_too_high"
    MARGIN_INSUFFICIENT = "margin_insufficient"
    EXCHANGE_UNAVAILABLE = "exchange_unavailable"
    QUANTITY_TOO_SMALL = "quantity_too_small"
    NOTIONAL_TOO_SMALL = "notional_too_small"
    LEVERAGE_SETUP_FAILED = "leverage_setup_failed"
    SYMBOL_NOT_TRADABLE = "symbol_not_tradable"
    # The venue itself refused a leg at submission - open-interest cap,
    # reduce-only mode, a symbol being wound down. Everything upstream (score,
    # spread, depth, margin) said yes, so nothing upstream will change its mind
    # next tick: the refusal is a property of the venue, not of the
    # opportunity.
    LEG_OPEN_REJECTED = "leg_open_rejected"


@dataclass(frozen=True, slots=True)
class EntryDecision:
    """Outcome of entry validation."""

    accepted: bool
    reason: RejectionReason | None = None

    @classmethod
    def accept(cls) -> EntryDecision:
        return cls(accepted=True, reason=None)

    @classmethod
    def reject(cls, reason: RejectionReason) -> EntryDecision:
        return cls(accepted=False, reason=reason)


class EntryValidator:
    """Pure pre-trade validation. Sits between the scorer output and the use-case that issues the open
    command.
    """

    def __init__(
        self,
        *,
        filter_config: FilterConfig,
        min_score: Ratio,
        min_liquidity: Ratio,
        live_basis_slippage_tolerance: SlippagePct,
    ) -> None:
        self._filter = filter_config
        self._min_score = min_score
        self._min_liquidity = min_liquidity
        self._basis_tolerance = live_basis_slippage_tolerance

    def validate(
        self,
        *,
        opportunity: ScoredOpportunity,
        live_entry_basis: SlippagePct,
        live_spread_hourly: Decimal,
        min_live_spread_hourly: Decimal,
    ) -> EntryDecision:
        if opportunity.score.fraction < self._min_score.fraction:
            return EntryDecision.reject(RejectionReason.SCORE_TOO_LOW)

        if opportunity.stats.liquidity_score.fraction < self._min_liquidity.fraction:
            return EntryDecision.reject(RejectionReason.LIQUIDITY_TOO_LOW)

        # live basis is worse than scored basis by more than tolerance?
        scored_basis = opportunity.stats.entry_basis.fraction
        drift = scored_basis - live_entry_basis.fraction  # positive => live is worse
        if drift > self._basis_tolerance.fraction:
            return EntryDecision.reject(RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED)

        if live_spread_hourly < min_live_spread_hourly:
            return EntryDecision.reject(RejectionReason.SPREAD_TOO_SHALLOW)

        return EntryDecision.accept()
