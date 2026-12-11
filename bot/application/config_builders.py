"""Pure dict -> domain config translators."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.services.config import (
    ExitConfig,
    FilterConfig,
    ScoringConfig,
    ScoringWeights,
)
from bot.domain.services.entry_cost import SCORING_COST_MODELS, STATIC
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct


__all__ = [
    "build_exit_config",
    "build_filter_config",
    "build_scoring_config",
]


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def build_scoring_config(cfg: dict) -> ScoringConfig:
    return ScoringConfig(
        weights=ScoringWeights(
            w_persistence=Ratio(_d(cfg.get("w_persistence", 0.3))),
            w_breakeven=Ratio(_d(cfg.get("w_breakeven", 0.3))),
            w_magnitude=Ratio(_d(cfg.get("w_magnitude", 0.25))),
            w_streak=Ratio(_d(cfg.get("w_streak", 0.0))),
            w_entry_penalty=Ratio(_d(cfg.get("w_entry_penalty", 0.1))),
        ),
        breakeven_max_hours=_d(cfg.get("breakeven_max_hours", 48)),
        magnitude_scale_apr=AnnualRate.from_percent(str(cfg.get("magnitude_scale_apr", 500))),
        streak_saturation_hours=_d(cfg.get("streak_saturation_hours", 48)),
        max_entry_spread_pct=SlippagePct.from_percent(str(cfg.get("max_entry_spread_pct", -0.5))),
        max_leg_interval_penalty_weight=_d(cfg.get("max_leg_interval_penalty_weight", 0)),
        max_leg_interval_penalty_signed=bool(cfg.get("max_leg_interval_penalty_signed", False)),
        exit_cost_enabled=bool(cfg.get("scoring_exit_cost_enabled", False)),
    )


def build_filter_config(cfg: dict, *, quantized_funding_venues: frozenset[str] = frozenset()) -> FilterConfig:
    max_apr_raw = cfg.get("max_avg_spread_3d_apr")
    # Baseline-floor gate. JSON value is in PERCENT APR (e.g. 15 = 15%),
    # matching the other APR knobs above.
    quantized_min_apr_raw = cfg.get("quantized_funding_min_apr")
    cost_model = str(cfg.get("scoring_cost_model", STATIC))
    if cost_model not in SCORING_COST_MODELS:
        raise ValueError(f"scoring_cost_model must be one of {SCORING_COST_MODELS}, got {cost_model!r}")
    return FilterConfig(
        scoring_cost_model=cost_model,
        min_rate_history_hours=_d(cfg.get("min_rate_history_hours", 24)),
        min_avg_spread_3d_apr=AnnualRate.from_percent(str(cfg.get("min_avg_spread_3d_apr", 180))),
        min_rate_stability_3d=Ratio(_d(cfg.get("min_rate_stability_3d", 0.62))),
        max_entry_spread_pct=SlippagePct.from_percent(str(cfg.get("max_entry_spread_pct", -0.5))),
        max_spread_decay_4h=Ratio(_d(cfg.get("max_spread_decay_4h", 1.0))),
        current_vs_avg_min_ratio=_d(cfg.get("current_vs_avg_min_ratio", 0)),
        max_avg_spread_3d_apr=(AnnualRate.from_percent(str(max_apr_raw)) if max_apr_raw is not None else None),
        max_funding_asymmetry_ratio=(
            _d(cfg["max_funding_asymmetry_ratio"]) if cfg.get("max_funding_asymmetry_ratio") is not None else None
        ),
        pessimistic_basis_enabled=bool(cfg.get("pessimistic_basis_enabled", False)),
        pessimistic_basis_bps_factor=_d(cfg.get("pessimistic_basis_bps_factor", 1)),
        quantized_funding_min_apr=(
            AnnualRate.from_percent(str(quantized_min_apr_raw))
            if quantized_min_apr_raw is not None
            else AnnualRate(Decimal(0))
        ),
        quantized_funding_venues=quantized_funding_venues,
    )


def build_exit_config(cfg: dict) -> ExitConfig:
    return ExitConfig(
        hard_stop_loss_pct=Ratio(_d(cfg.get("hard_stop_loss_pct", 0)) or Decimal(0)),
        min_hold_apr_24h=AnnualRate.from_percent(str(cfg.get("min_hold_apr_24h", 50))),
        inversion_grace_hours=_d(cfg.get("inversion_grace_hours", 4)),
        bleeding_min_hold_hours=_d(cfg.get("bleeding_min_hold_hours", 14)),
        rolling_funding_hours=_d(cfg.get("rolling_funding_hours", 0)),
        max_hold_days=_d(cfg.get("max_hold_days", 7)),
        opportunity_cost_ratio=_d(cfg.get("opp_cost_ratio", 1.5)),
        opp_cost_size_weight_power=_d(cfg.get("opp_cost_size_weight_power", 0)),
        opp_cost_min_hold_hours=_d(cfg.get("opp_cost_min_hold_hours", 0)),
        inversion_min_hold_hours=_d(cfg.get("inversion_min_hold_hours", 0)),
        bleeding_settlement_skew_hours=_d(cfg.get("bleeding_settlement_skew_hours", 0)),
        margin_pre_liq_threshold=Ratio(_d(cfg.get("margin_pre_liq_threshold", 0)) or Decimal(0)),
        account_margin_exit_ratio=Ratio(_d(cfg.get("account_margin_exit_ratio", 0)) or Decimal(0)),
        take_profit_pct_unrealized=Ratio(_d(cfg.get("take_profit_pct_unrealized", 0)) or Decimal(0)),
    )
