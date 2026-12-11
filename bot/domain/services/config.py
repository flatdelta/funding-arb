"""Config value objects for domain services."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from bot.domain.errors import InvalidPercentageError
from bot.domain.value_objects.percentages import AnnualRate, FeeRate, Ratio, SlippagePct


@dataclass(frozen=True, slots=True)
class ScoringWeights:
    """Weights for the five scoring components. Must be non-negative; we do not require them to sum to
    1 because `w_entry_penalty` subtracts from the total.
    """

    w_persistence: Ratio
    w_breakeven: Ratio
    w_magnitude: Ratio
    w_streak: Ratio
    w_entry_penalty: Ratio


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Parameters controlling how CompositeScorer translates PairStats -> score."""

    weights: ScoringWeights

    # Normalization scales
    breakeven_max_hours: Decimal  # breakeven_score = 0 when breakeven >= this
    magnitude_scale_apr: AnnualRate  # magnitude_score = 1 when APR >= this (pre-clamp)
    streak_saturation_hours: Decimal  # streak_score = 1 when streak >= this
    max_entry_spread_pct: SlippagePct  # entry_penalty = 1 when entry_basis = this
    max_leg_interval_penalty_weight: Decimal = Decimal(0)
    max_leg_interval_penalty_signed: bool = False
    # Charge the exit's taker crossing (`PairStats.crossing_cost`, the same
    # per-leg estimate the pessimistic basis charges for the entry) to
    # breakeven as well. False = entry-only breakeven (legacy behaviour).
    exit_cost_enabled: bool = False

    def __post_init__(self) -> None:  # pragma: no cover - validation guards; config builder pre-validates
        if self.breakeven_max_hours <= 0:
            raise InvalidPercentageError(f"breakeven_max_hours must be positive, got {self.breakeven_max_hours}")
        if self.streak_saturation_hours <= 0:
            raise InvalidPercentageError(
                f"streak_saturation_hours must be positive, got {self.streak_saturation_hours}"
            )
        if self.magnitude_scale_apr.fraction <= 0:
            raise InvalidPercentageError("magnitude_scale_apr must be positive")


@dataclass(frozen=True, slots=True)
class FilterConfig:
    """Hard-filter thresholds applied before scoring."""

    min_rate_history_hours: Decimal
    min_avg_spread_3d_apr: AnnualRate
    min_rate_stability_3d: Ratio
    max_entry_spread_pct: SlippagePct  # entries worse than this are rejected
    max_spread_decay_4h: Ratio = field(default_factory=lambda: Ratio(Decimal("1")))  # 1.0 = disabled
    current_vs_avg_min_ratio: Decimal = Decimal("0")
    # Upper-bound APR cap to exclude spike-prone delisting/launch funding events.
    max_avg_spread_3d_apr: AnnualRate | None = None
    max_funding_asymmetry_ratio: Decimal | None = None
    pessimistic_basis_enabled: bool = False
    pessimistic_basis_bps_factor: Decimal = Decimal(1)
    # Where a leg's crossing cost comes from. "static" = the profile
    # half-spread times `pessimistic_basis_bps_factor` (legacy); "book_impact"
    # = the leg's measured book at scan time (`entry_cost.book_impact_bps`),
    # falling back to static for a leg whose book was not measured.
    scoring_cost_model: str = "static"
    quantized_funding_min_apr: AnnualRate = field(default_factory=lambda: AnnualRate(Decimal(0)))
    quantized_funding_venues: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    """Fee table for one exchange. Used by EntryCostEstimator to compute round-trip fees for a hedged
    pair.
    """

    maker: FeeRate
    taker: FeeRate


@dataclass(frozen=True, slots=True)
class ExitConfig:
    """Thresholds for the ExitPolicy."""

    hard_stop_loss_pct: Ratio  # close if loss > this fraction of notional
    min_hold_apr_24h: AnnualRate  # close if avg_3d_apr falls below this after min hold
    inversion_grace_hours: Decimal  # how long we tolerate a negative spread
    bleeding_min_hold_hours: Decimal  # hold at least this long before bleeding triggers
    rolling_funding_hours: Decimal  # lookback for rolling-funding exit (0 = disabled)
    max_hold_days: Decimal  # absolute safety cap
    opportunity_cost_ratio: Decimal  # exit if best alt score > current * this
    inversion_min_hold_hours: Decimal = Decimal("0")
    # Settlement-phase gate on the bleeding branch. The branch sums two legs
    # and compares the total to exactly zero, but the legs do not settle
    # together: aster pays hourly while its CEX counterparts settle on 4h and
    # 8h grids, so between the slow leg's settlements the fast leg's payments
    # accumulate unopposed and the sum oscillates with the slow leg's period.
    bleeding_settlement_skew_hours: Decimal = Decimal("0")
    # Pre-liquidation exit threshold on the margin model's ratio (1 = fully
    # backed, 0 = the venue liquidates). Closes the position when EITHER leg
    # reads below this.
    margin_pre_liq_threshold: Ratio = field(default_factory=lambda: Ratio(Decimal(0)))
    # Account-level margin pressure exit (defect-2). When a venue's account
    # margin_ratio (used/equity) exceeds this, close one position with a leg
    # there to relieve pressure - both legs (hedge integrity), preferring the
    # most profitable; if all are in loss, the one closest to liquidation
    # (lowest per-leg margin_ratio).
    account_margin_exit_ratio: Ratio = field(default_factory=lambda: Ratio(Decimal(0)))
    # Capital-weighted opportunity cost. When > 0, the existing position's
    # score is scaled by (deployed_notional / target_notional)^power before the
    # opp_cost_ratio comparison; the profitability gate is also dropped.
    opp_cost_size_weight_power: Decimal = Decimal(0)
    opp_cost_min_hold_hours: Decimal = Decimal(0)
    # Take-profit threshold on UNREALIZED PnL, as fraction of TOTAL notional
    # (both legs combined = position_size_usd * 2). When > 0, close once
    # `unrealized_pnl_usd >= take_profit_pct_unrealized * position_size_usd * 2`.
    take_profit_pct_unrealized: Ratio = field(default_factory=lambda: Ratio(Decimal(0)))
