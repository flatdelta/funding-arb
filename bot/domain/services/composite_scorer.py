"""CompositeScorer - translates PairStats into a ScoredOpportunity."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.pair_stats import PairStats
from bot.domain.services.config import FeeSchedule, ScoringConfig
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import Ratio


@dataclass(frozen=True, slots=True)
class ExpectedDailyFundingInput:
    """Inputs needed to translate hourly spread -> USD/day expectation."""

    notional_usd: Decimal  # assumed notional for expected_daily_funding


class CompositeScorer:
    """Stateless scorer. Construction takes the configuration once; `score()` is a pure function of
    (stats, fees, notional).
    """

    def __init__(self, config: ScoringConfig) -> None:
        self._cfg = config

    def score(
        self,
        stats: PairStats,
        *,
        long_fees: FeeSchedule,
        short_fees: FeeSchedule,
        notional_usd: Decimal,
    ) -> ScoredOpportunity:
        cfg = self._cfg

        # Round-trip fees (long + short, each 2 trades, using taker as
        #    conservative upper bound; scorer takes the cost as a single
        total_fees = (
            long_fees.taker.fraction + long_fees.taker.fraction + short_fees.taker.fraction + short_fees.taker.fraction
        )  # = 2 * (long_taker + short_taker); matches legacy "round-trip" convention

        # Breakeven hours
        # entry_basis is signed; only the NEGATIVE part is a cost we must recover.
        entry_cost = Decimal(0)
        if stats.entry_basis.fraction < 0:
            entry_cost = -stats.entry_basis.fraction  # make it positive
        # The exit crosses both books again. Charged to breakeven only when
        # enabled; always reported in the EV breakdown below.
        exit_cost = stats.crossing_cost
        total_entry_cost = entry_cost + total_fees + (exit_cost if cfg.exit_cost_enabled else Decimal(0))

        # avg_spread_apr_3d is annualized; convert back to hourly for breakeven calc.
        # apr = hourly * 8760  =>  hourly = apr / 8760
        hourly_rate = stats.avg_spread_apr_3d.fraction / Decimal(8760)
        breakeven_hours = total_entry_cost / hourly_rate if hourly_rate > 0 else Decimal(9999)

        # Persistence component
        persistence_score = stats.stability_3d  # already a Ratio [0, 1]

        # Breakeven component
        if breakeven_hours <= 0 or breakeven_hours >= cfg.breakeven_max_hours:
            breakeven_score = Ratio.zero()
        else:
            # Linear decay: full score at 0h, zero at max_hours
            frac = Decimal(1) - (breakeven_hours / cfg.breakeven_max_hours)
            breakeven_score = Ratio(_clamp_unit(frac))

        # Magnitude component
        magnitude_raw = stats.avg_spread_apr_3d.fraction / cfg.magnitude_scale_apr.fraction
        magnitude_score = Ratio(_clamp_unit(magnitude_raw))

        # Streak component
        if cfg.weights.w_streak.fraction > 0 and stats.streak_hours > 0:
            streak_raw = stats.streak_hours / cfg.streak_saturation_hours
            streak_score = Ratio(_clamp_unit(streak_raw))
        else:
            streak_score = Ratio.zero()

        # Entry penalty
        # entry_basis is negative when we pay to enter; only then is penalty > 0.
        if stats.entry_basis.fraction >= 0:
            entry_penalty = Ratio.zero()
        else:
            # max_entry_spread_pct is expressed as the most-negative allowed value;
            # we penalize proportionally.
            max_neg_abs = -cfg.max_entry_spread_pct.fraction
            if max_neg_abs <= 0:  # pragma: no cover - guard for misconfigured non-negative cap
                entry_penalty = Ratio.one()
            else:
                ratio_val = (-stats.entry_basis.fraction) / max_neg_abs
                entry_penalty = Ratio(_clamp_unit(ratio_val))

        # Composite
        w = cfg.weights
        raw_score = (
            w.w_persistence.fraction * persistence_score.fraction
            + w.w_breakeven.fraction * breakeven_score.fraction
            + w.w_magnitude.fraction * magnitude_score.fraction
            + w.w_streak.fraction * streak_score.fraction
            - w.w_entry_penalty.fraction * entry_penalty.fraction
        )

        # Max-leg-interval penalty (tick-miss risk on exit).
        if cfg.max_leg_interval_penalty_weight > 0:
            long_iv = stats.current_spread.long_rate.interval_hours
            short_iv = stats.current_spread.short_rate.interval_hours
            if cfg.max_leg_interval_penalty_signed:
                long_rate_h = stats.current_spread.long_rate.hourly
                short_rate_h = stats.current_spread.short_rate.hourly
                # Long leg pays at-tick if long_rate > 0 (we hold long, we pay).
                # -> tick-miss = avoided payment = no penalty. Long leg receives
                # at-tick if long_rate < 0. -> tick-miss = lost income =
                # penalise by long_iv.
                long_pen_iv = long_iv if long_rate_h < 0 else 0
                # Short leg receives at-tick if short_rate > 0 (we hold short).
                # -> tick-miss = lost income = penalise by short_iv.
                short_pen_iv = short_iv if short_rate_h > 0 else 0
                interval_penalty = Decimal(max(long_pen_iv, short_pen_iv)) / Decimal(8)
            else:
                interval_penalty = Decimal(max(long_iv, short_iv)) / Decimal(8)
            raw_score = raw_score - cfg.max_leg_interval_penalty_weight * interval_penalty

        clamped = _clamp_unit(raw_score)

        # Multiplicative liquidity adjustment
        final_score = Ratio(_clamp_unit(clamped * stats.liquidity_score.fraction))

        # Expected daily funding in USD:
        #   hourly_rate * 24 * notional
        expected_daily_funding = Money(hourly_rate * Decimal(24) * notional_usd)

        # Expected value over the scorer's own horizon, in USD.
        horizon = cfg.breakeven_max_hours

        return ScoredOpportunity(
            ev_horizon_hours=horizon,
            ev_funding_usd=hourly_rate * horizon * notional_usd,
            ev_fees_usd=total_fees * notional_usd,
            ev_entry_usd=entry_cost * notional_usd,
            ev_exit_usd=exit_cost * notional_usd,
            stats=stats,
            score=final_score,
            persistence_score=persistence_score,
            breakeven_score=breakeven_score,
            magnitude_score=magnitude_score,
            streak_score=streak_score,
            entry_penalty=entry_penalty,
            breakeven_hours=breakeven_hours,
            expected_daily_funding=expected_daily_funding,
        )


def _clamp_unit(value: Decimal) -> Decimal:
    if value < 0:  # pragma: no cover - clamp branch (covered indirectly by composite-scorer tests)
        return Decimal(0)
    if value > 1:
        return Decimal(1)
    return value
