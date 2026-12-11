"""Given a position's current observable state (PnL, age, recent stats, alternatives), decide whether
to close and why.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.pair_stats import PairStats
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.services.config import ExitConfig
from bot.domain.services.liquidation_policy import MarginHealth
from bot.domain.value_objects.money import Money


# Decision VO


@dataclass(frozen=True, slots=True)
class ExitDecision:
    """Outcome of an exit evaluation. `should_exit=False` means hold; otherwise `reason` is set."""

    should_exit: bool
    reason: ExitReason | None
    new_inversion_watermark: datetime | None
    branch: str | None = None


# Tick input


@dataclass(frozen=True, slots=True)
class ExitTick:
    """All observable inputs to the exit decision at a single tick."""

    position: Position
    unrealized_pnl: Money  # mark-to-market basis + funding - fees
    current_stats: PairStats | None  # may be None if data is missing
    alternatives: tuple[ScoredOpportunity, ...]
    now: datetime
    position_size_usd: Decimal
    # Watermark from the previous tick, or None if this is the first
    # observation of a negative spread.
    inversion_started_at: datetime | None
    # Margin health from whichever model the caller runs: the isolated per-leg
    # `PositionMarginStatus` (backtester) or the venue-level
    # `CrossMarginStatus`. When None the pre-liq branch (priority 0) is skipped
    # - tests, callers that don't compute margins, and a live tick on which a
    # venue could not be read.
    margin_status: MarginHealth | None = None
    # When each leg's venue last paid this position, keyed by exchange name.
    # Read from the funding ledger, whose `recorded_at` moves only when a leg's
    # cumulative funding changes - so it is the last settlement, to within one
    # tick.
    last_funding_settlement: Mapping[str, datetime] | None = None


def _settlement_phase_is_comparable(tick: ExitTick, *, skew_hours: Decimal) -> bool:
    """Is the two-leg funding sum being read at an instant worth comparing?"""
    if skew_hours <= 0:
        return True
    settlements = tick.last_funding_settlement
    if settlements is None:
        return True

    pair = tick.position.pair
    long_at = settlements.get(pair.long_exchange.name)
    short_at = settlements.get(pair.short_exchange.name)
    if long_at is None or short_at is None:
        # A leg that has never paid has been accruing unopposed for the whole
        # hold. That is the artefact in its purest form, not a reason to fire.
        return False

    skew = abs((long_at - short_at).total_seconds()) / 3600
    return Decimal(str(skew)) <= skew_hours


# The service


class ExitPolicy:
    def __init__(self, config: ExitConfig) -> None:
        self._cfg = config

    @property
    def account_margin_exit_fraction(self) -> Decimal:
        """Account-level margin-pressure exit threshold as a fraction (0 = disabled)."""
        return self._cfg.account_margin_exit_ratio.fraction

    @property
    def margin_pre_liq_fraction(self) -> Decimal:
        """Pre-liq exit threshold on the margin model's ratio (0 = disabled)."""
        return self._cfg.margin_pre_liq_threshold.fraction

    def evaluate(self, tick: ExitTick) -> ExitDecision:
        cfg = self._cfg
        pos = tick.position

        # 0. Pre-liquidation margin check
        # Closes before the exchange liquidates.
        if cfg.margin_pre_liq_threshold.fraction > 0 and tick.margin_status is not None:
            min_ratio = tick.margin_status.min_ratio
            if min_ratio < cfg.margin_pre_liq_threshold.fraction:
                return ExitDecision(
                    should_exit=True,
                    reason=ExitReason.BASIS_DIVERGED,  # margin loss is basis-driven
                    new_inversion_watermark=None,
                    branch=tick.margin_status.exit_branch,
                )

        # 1. Hard stop loss
        if cfg.hard_stop_loss_pct.fraction > 0:
            loss_fraction = -tick.unrealized_pnl.amount / tick.position_size_usd
            if loss_fraction > cfg.hard_stop_loss_pct.fraction:
                return ExitDecision(
                    should_exit=True,
                    reason=ExitReason.BASIS_DIVERGED,  # hard loss is typically basis-driven
                    new_inversion_watermark=None,
                    branch="hard_stop_loss",
                )
            # Note: a dedicated ExitReason.HARD_STOP_LOSS could be added; kept
            # concise here to match the existing enum.

        # 1.5 Take profit
        # Close when UNREALIZED PnL reaches X% of TOTAL notional (both legs
        # combined = position_size_usd * 2). Fires after margin/HSL safety,
        # before basis/decay/opp-cost branches - we want to lock in profit
        # before slow-decay or peak-then-decay sets in.
        if cfg.take_profit_pct_unrealized.fraction > 0 and tick.position_size_usd > 0:
            tp_threshold = cfg.take_profit_pct_unrealized.fraction * tick.position_size_usd * Decimal(2)
            if tick.unrealized_pnl.amount >= tp_threshold:
                return ExitDecision(
                    should_exit=True,
                    reason=ExitReason.TAKE_PROFIT,
                    new_inversion_watermark=None,
                    branch="take_profit",
                )

        # 2. Bleeding check (net funding negative after min hold)
        hold_h = pos.hold_duration_hours(now=tick.now)
        if (
            hold_h > cfg.bleeding_min_hold_hours
            and pos.funding_received.amount < 0
            and _settlement_phase_is_comparable(tick, skew_hours=cfg.bleeding_settlement_skew_hours)
        ):
            return ExitDecision(
                should_exit=True,
                reason=ExitReason.RATE_STOP_LOSS,
                new_inversion_watermark=None,
                branch="bleeding_negative_funding",
            )

        # 3. Inversion / basis divergence
        stats = tick.current_stats
        watermark = tick.inversion_started_at
        if stats is not None:
            current_apr = stats.current_spread.apr.fraction if stats.current_spread is not None else None
            if current_apr is not None and current_apr < 0:
                # We're in inversion. Start tracking if we weren't before.
                new_wm = watermark if watermark is not None else tick.now
                inversion_hours = Decimal((tick.now - new_wm).total_seconds()) / Decimal(3600)
                if inversion_hours > cfg.inversion_grace_hours and hold_h >= cfg.inversion_min_hold_hours:
                    return ExitDecision(
                        should_exit=True,
                        reason=ExitReason.BASIS_DIVERGED,
                        new_inversion_watermark=new_wm,
                        branch="funding_inversion",
                    )
                # Not yet time to exit - tell caller to remember the watermark
                watermark = new_wm
            else:
                # Back in a positive regime - reset watermark
                watermark = None

            # 4. Spread decayed below hold threshold
            min_hold_for_decay = max(cfg.bleeding_min_hold_hours, Decimal(8))
            if hold_h > min_hold_for_decay and stats.avg_spread_apr_3d.fraction < cfg.min_hold_apr_24h.fraction:
                return ExitDecision(
                    should_exit=True,
                    reason=ExitReason.SPREAD_DECAYED,
                    new_inversion_watermark=watermark,
                    branch="avg_apr_below_threshold",
                )

        # 5. Opportunity cost
        # When opp_cost_size_weight_power > 0: scale current_score by
        # (deployed/target)^power and drop the profitability gate. This lets
        # vol-sized small positions be cycled by full-size opps.
        weighting_active = cfg.opp_cost_size_weight_power > 0
        require_profit = not weighting_active
        # #4b: don't let opp_cost churn a fresh position before it has had time
        # to collect funding (min-hold gate; 0 = legacy no-gate).
        opp_cost_hold_ok = hold_h >= cfg.opp_cost_min_hold_hours
        if (
            opp_cost_hold_ok
            and tick.alternatives
            and stats is not None
            and (not require_profit or tick.unrealized_pnl.amount > 0)
        ):  # pragma: no cover - opp-cost trigger gate (live multi-symbol)
            current_score_obj = _score_for_position(pos, tick.alternatives)
            current_score_fraction: Decimal | None = (
                current_score_obj.fraction if current_score_obj is not None else None
            )
            # Capital-weighted special case: if the held symbol has been
            # filtered out of alternatives (score below min_entry_score, or
            # liquidity check failed), `current_score` is None - the legacy
            # branch then bails and the position stays. For vol-sized small
            # positions that's a stuck slot: the symbol isn't even good enough
            # to re-open, but the held position blocks new entries.
            if (
                current_score_fraction is None
                and weighting_active
                and pos.long_leg is not None
                and tick.position_size_usd > 0
            ):
                size_ratio = pos.long_leg.notional.amount / tick.position_size_usd
                if size_ratio < Decimal("0.2"):
                    current_score_fraction = Decimal(0)

            if current_score_fraction is not None:
                best_other = max(
                    (o for o in tick.alternatives if o.symbol != pos.symbol),
                    default=None,
                    key=lambda o: o.score.fraction,
                )
                if best_other is not None:  # pragma: no cover - opportunity-cost ranking branch (live multi-symbol)
                    size_factor = Decimal(1)
                    if weighting_active and pos.long_leg is not None and tick.position_size_usd > 0:
                        deployed = pos.long_leg.notional.amount
                        ratio = deployed / tick.position_size_usd
                        if ratio < Decimal("0.01"):
                            ratio = Decimal("0.01")
                        elif ratio > Decimal(1):
                            ratio = Decimal(1)
                        # Decimal lacks fractional powers natively; fall back
                        # via float - sweep precision is not critical here.
                        size_factor = Decimal(str(float(ratio) ** float(cfg.opp_cost_size_weight_power)))
                    effective_score = current_score_fraction * size_factor
                    threshold_score = effective_score * cfg.opportunity_cost_ratio
                    if best_other.score.fraction > threshold_score:
                        return ExitDecision(
                            should_exit=True,
                            reason=ExitReason.SPREAD_DECAYED,
                            new_inversion_watermark=watermark,
                            branch="opportunity_cost",
                        )

        # 6. Max hold
        if hold_h / Decimal(24) > cfg.max_hold_days:
            return ExitDecision(
                should_exit=True,
                reason=ExitReason.MAX_HOLD_EXCEEDED,
                new_inversion_watermark=watermark,
                branch="max_hold_days",
            )

        # No exit condition met
        return ExitDecision(
            should_exit=False,
            reason=None,
            new_inversion_watermark=watermark,
            branch=None,
        )


# helpers


def _score_for_position(  # type: ignore[no-untyped-def]
    position: Position,
    alternatives: tuple[ScoredOpportunity, ...],
):
    """Find the alternative entry scored for the same symbol, if any."""
    for opp in alternatives:
        if opp.symbol == position.symbol:
            return opp.score
    return None
