from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from bot.domain.entities.position_types import ExitReason
from bot.domain.services.config import ExitConfig
from bot.domain.services.exit_policy import ExitPolicy, ExitTick
from bot.domain.value_objects import FundingRate, Spread
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
)
from bot.tests.unit.domain.entities._builders import (
    FROZEN_TIME,
    make_entry_slippage,
    make_long_fill,
    make_pair_stats,
    make_position,
    make_short_fill,
)


def _open_pos():
    pos = make_position()
    pos.open(
        long_fill=make_long_fill(),
        short_fill=make_short_fill(),
        entry_slippage=make_entry_slippage(),
        occurred_at=FROZEN_TIME,
    )
    pos.pull_events()
    return pos


def _cfg(
    hard_stop_loss_pct: str = "0.05",
    min_hold_apr: str = "0.5",
    inversion_grace_h: str = "4",
    bleeding_min_hold_h: str = "14",
    max_hold_days: str = "7",
    opp_cost_ratio: str = "1.5",
    margin_pre_liq_threshold: str = "0",
    opp_cost_size_weight_power: str = "0",
    take_profit_pct_unrealized: str = "0",
    opp_cost_min_hold_h: str = "0",
    bleeding_settlement_skew_h: str = "0",
) -> ExitConfig:
    return ExitConfig(
        hard_stop_loss_pct=Ratio.from_fraction(hard_stop_loss_pct),
        min_hold_apr_24h=AnnualRate.from_fraction(min_hold_apr),
        inversion_grace_hours=Decimal(inversion_grace_h),
        bleeding_min_hold_hours=Decimal(bleeding_min_hold_h),
        rolling_funding_hours=Decimal(0),
        max_hold_days=Decimal(max_hold_days),
        opportunity_cost_ratio=Decimal(opp_cost_ratio),
        margin_pre_liq_threshold=Ratio.from_fraction(margin_pre_liq_threshold),
        opp_cost_size_weight_power=Decimal(opp_cost_size_weight_power),
        take_profit_pct_unrealized=Ratio.from_fraction(take_profit_pct_unrealized),
        opp_cost_min_hold_hours=Decimal(opp_cost_min_hold_h),
        bleeding_settlement_skew_hours=Decimal(bleeding_settlement_skew_h),
    )


def _margin_status(*, long_ratio: str, short_ratio: str):
    """Build a synthetic PositionMarginStatus with given per-leg ratios."""
    from bot.domain.services.liquidation_policy import LegMarginStatus, PositionMarginStatus

    def leg(side: str, ratio: str) -> LegMarginStatus:
        ratio_d = Decimal(ratio)
        margin = Decimal("100")
        return LegMarginStatus(
            side=side,
            initial_margin=margin,
            unrealized_loss=margin * (Decimal(1) - ratio_d),
            max_loss=margin * Decimal("0.995"),
            margin_remaining=margin * ratio_d,
            margin_ratio=ratio_d,
            liquidation_price=Decimal(0),
            is_liquidated=ratio_d <= 0,
        )

    return PositionMarginStatus(long_leg=leg("long", long_ratio), short_leg=leg("short", short_ratio))


def _stats_with_spread_apr(apr_fraction: str, current_apr_fraction: str):
    """Build PairStats where avg_3d_apr and current_spread.apr are set to known values."""
    stats = make_pair_stats(avg_apr_3d=apr_fraction)
    # Override current_spread via a manual construction (frozen dataclass).
    from dataclasses import replace

    from bot.domain.services.rate_persistence import CurrentSpread

    # CurrentSpread requires hourly; derive from apr: hourly = apr / 8760
    hourly = Decimal(current_apr_fraction) / Decimal(8760)
    cs = CurrentSpread(hourly=hourly, timestamp=FROZEN_TIME)
    return replace(stats, current_spread=cs) if False else stats  # PairStats doesn't have current_spread in that role


def _stats_with_inverted_spread():
    """Pair stats with current_spread.apr negative (funding inverted)."""
    base = make_pair_stats(avg_apr_3d="2.0")
    long_rate = FundingRate.of_raw("0.0003", interval_hours=1)
    short_rate = FundingRate.of_raw("0.0001", interval_hours=1)
    inverted = Spread(long_rate=long_rate, short_rate=short_rate)
    return replace(base, current_spread=inverted)


def _stats_with_low_avg_apr(apr: str = "0.10"):
    """Pair stats where 3d-avg APR fell below min_hold_apr_24h."""
    base = make_pair_stats(avg_apr_3d=apr)
    long_rate = FundingRate.of_raw("0.0001", interval_hours=1)
    short_rate = FundingRate.of_raw("0.0003", interval_hours=1)
    pos_spread = Spread(long_rate=long_rate, short_rate=short_rate)
    return replace(base, current_spread=pos_spread)


# Note: our PairStats.current_spread is a Spread (two FundingRates), not a CurrentSpread.


class TestPreLiqMarginThreshold:
    """Pre-liquidation per-leg margin branch (priority 0, fires before HSL)."""

    def test_triggers_when_either_leg_below_threshold(self):
        # threshold 0.3 -> close when min_ratio < 0.30
        pos = _open_pos()
        svc = ExitPolicy(_cfg(margin_pre_liq_threshold="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-1"),  # aggregate small - HSL would not fire
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            margin_status=_margin_status(long_ratio="0.85", short_ratio="0.10"),  # short leg drained
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "margin_pre_liq"
        assert d.reason is ExitReason.BASIS_DIVERGED

    def test_does_not_trigger_when_both_legs_safe(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(margin_pre_liq_threshold="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            margin_status=_margin_status(long_ratio="0.85", short_ratio="0.50"),
        )
        d = svc.evaluate(tick)
        assert not d.should_exit

    def test_disabled_when_threshold_zero(self):
        # Default threshold 0 -> branch never fires regardless of margin
        pos = _open_pos()
        svc = ExitPolicy(_cfg())  # default margin_pre_liq_threshold="0"
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            margin_status=_margin_status(long_ratio="0.05", short_ratio="0.05"),  # both nearly liquidated
        )
        d = svc.evaluate(tick)
        assert not d.should_exit

    def test_disabled_when_margin_status_none(self):
        # No margin_status passed -> branch silently skipped
        pos = _open_pos()
        svc = ExitPolicy(_cfg(margin_pre_liq_threshold="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            # margin_status defaults to None
        )
        d = svc.evaluate(tick)
        assert not d.should_exit

    def test_fires_before_hsl(self):
        # When both pre-liq and aggregate HSL would fire, pre-liq wins (priority 0)
        pos = _open_pos()
        svc = ExitPolicy(_cfg(hard_stop_loss_pct="0.02", margin_pre_liq_threshold="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-50"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            margin_status=_margin_status(long_ratio="0.20", short_ratio="0.85"),
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "margin_pre_liq"  # not "hard_stop_loss"


class TestHardStopLoss:
    def test_triggers_when_loss_exceeds_threshold(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(hard_stop_loss_pct="0.02"))  # 2%
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-50"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit

    def test_does_not_trigger_when_within_limit(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(hard_stop_loss_pct="0.05"))  # 5%
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-5"),  # -1.25%
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit


class TestTakeProfit:
    """TP closes when unrealized_pnl >= take_profit_pct_unrealized * position_size_usd * 2."""

    def test_triggers_at_threshold(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(take_profit_pct_unrealized="0.01"))  # 1% of total
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("8.00"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.reason.value == "take_profit"
        assert d.branch == "take_profit"

    def test_does_not_trigger_below_threshold(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(take_profit_pct_unrealized="0.01"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("7.99"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit

    def test_disabled_by_default(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg())  # no TP set
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("100"),  # huge gain, but TP disabled
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        # Should not trigger TP branch; may exit elsewhere but not via take_profit
        assert d.branch != "take_profit"

    def test_does_not_trigger_on_loss(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(take_profit_pct_unrealized="0.02"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-5"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.branch != "take_profit"


class TestBleedingSettlementPhase:
    """The bleeding branch must read a sum both legs have been paid into."""

    def _bleeding_tick(self, *, settlements, hours_held: int = 20):
        pos = _open_pos()
        pos.accrue_funding(exchange="aster", amount=Money.usd("-2"), occurred_at=FROZEN_TIME)
        return pos, ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-2"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=hours_held),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
            last_funding_settlement=settlements,
        )

    def test_gate_disabled_fires_regardless_of_skew(self):
        """skew_hours=0 is the legacy behaviour and must stay bit-for-bit."""
        _, tick = self._bleeding_tick(
            settlements={
                "aster": FROZEN_TIME + timedelta(hours=20),
                "binance": FROZEN_TIME + timedelta(hours=12),  # 8h behind
            }
        )
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14")).evaluate(tick)
        assert d.should_exit
        assert d.branch == "bleeding_negative_funding"

    def test_fires_when_both_legs_settled_together(self):
        _, tick = self._bleeding_tick(
            settlements={
                "aster": FROZEN_TIME + timedelta(hours=20),
                "binance": FROZEN_TIME + timedelta(hours=19, minutes=45),
            }
        )
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14", bleeding_settlement_skew_h="1")).evaluate(tick)
        assert d.should_exit
        assert d.branch == "bleeding_negative_funding"

    def test_holds_when_one_leg_is_hours_behind(self):
        """The live artefact: the fast leg just debited, the slow leg has not paid."""
        _, tick = self._bleeding_tick(
            settlements={
                "aster": FROZEN_TIME + timedelta(hours=20),
                "binance": FROZEN_TIME + timedelta(hours=17),  # 3h of unopposed accrual
            }
        )
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14", bleeding_settlement_skew_h="1")).evaluate(tick)
        assert not d.should_exit

    def test_holds_when_a_leg_has_never_settled(self):
        """One leg accruing alone for the whole hold is the artefact at its purest."""
        _, tick = self._bleeding_tick(settlements={"aster": FROZEN_TIME + timedelta(hours=20)})
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14", bleeding_settlement_skew_h="1")).evaluate(tick)
        assert not d.should_exit

    def test_stands_aside_when_caller_cannot_say(self):
        """No settlement data must not suppress a real bleeding exit."""
        _, tick = self._bleeding_tick(settlements=None)
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14", bleeding_settlement_skew_h="1")).evaluate(tick)
        assert d.should_exit
        assert d.branch == "bleeding_negative_funding"

    def test_gate_does_not_block_later_branches(self):
        """A vetoed bleed still lets the ladder continue past branch 2."""
        pos = _open_pos()
        pos.accrue_funding(exchange="aster", amount=Money.usd("-2"), occurred_at=FROZEN_TIME)
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-2"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(days=9),  # past max_hold_days=7
            position_size_usd=Decimal(400),
            inversion_started_at=None,
            last_funding_settlement={
                "aster": FROZEN_TIME + timedelta(days=9),
                "binance": FROZEN_TIME + timedelta(days=8),
            },
        )
        d = ExitPolicy(_cfg(bleeding_min_hold_h="14", bleeding_settlement_skew_h="1")).evaluate(tick)
        assert d.should_exit
        assert d.reason is ExitReason.MAX_HOLD_EXCEEDED


class TestBleeding:
    def test_triggers_after_min_hold_with_negative_funding(self):
        pos = _open_pos()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("-2"),
            occurred_at=FROZEN_TIME,
        )
        svc = ExitPolicy(_cfg(bleeding_min_hold_h="14"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-2"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=20),  # past min-hold
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.reason is ExitReason.RATE_STOP_LOSS

    def test_does_not_trigger_before_min_hold(self):
        pos = _open_pos()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("-2"),
            occurred_at=FROZEN_TIME,
        )
        svc = ExitPolicy(_cfg(bleeding_min_hold_h="14"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-2"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=5),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit


class TestMaxHold:
    def test_triggers_after_max_days(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(max_hold_days="3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("10"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(days=4),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.reason is ExitReason.MAX_HOLD_EXCEEDED


class TestInversionWatermark:
    """The watermark is the key piece of non-state in this pure service."""

    def test_first_observation_sets_watermark(self):
        from dataclasses import replace

        from bot.domain.services.rate_persistence import CurrentSpread

        stats = make_pair_stats()
        # Force a negative current spread
        _neg_spread = CurrentSpread(hourly=Decimal("-0.00001"), timestamp=FROZEN_TIME)
        # Our PairStats has a `current_spread` of type Spread, not CurrentSpread.
        from bot.domain.value_objects.funding_rate import FundingRate
        from bot.domain.value_objects.spread import Spread

        bad_spread = Spread(
            long_rate=FundingRate.of_raw("0.0005", interval_hours=8),
            short_rate=FundingRate.of_raw("0.0001", interval_hours=8),
        )
        inv_stats = replace(stats, current_spread=bad_spread)

        pos = _open_pos()
        svc = ExitPolicy(_cfg(inversion_grace_h="4"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("1"),
            current_stats=inv_stats,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit  # not yet past grace
        assert d.new_inversion_watermark == FROZEN_TIME + timedelta(hours=1)

    def test_grace_expired_triggers_basis_diverged(self):
        from dataclasses import replace

        from bot.domain.value_objects.funding_rate import FundingRate
        from bot.domain.value_objects.spread import Spread

        stats = make_pair_stats()
        bad_spread = Spread(
            long_rate=FundingRate.of_raw("0.0005", interval_hours=8),
            short_rate=FundingRate.of_raw("0.0001", interval_hours=8),
        )
        inv_stats = replace(stats, current_spread=bad_spread)

        pos = _open_pos()
        svc = ExitPolicy(_cfg(inversion_grace_h="4"))
        inversion_started = FROZEN_TIME + timedelta(hours=1)
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("1"),
            current_stats=inv_stats,
            alternatives=(),
            now=inversion_started + timedelta(hours=5),  # past grace
            position_size_usd=Decimal(400),
            inversion_started_at=inversion_started,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.reason is ExitReason.BASIS_DIVERGED

    def test_return_to_positive_resets_watermark(self):
        """If spread becomes positive again, watermark should clear."""
        pos = _open_pos()
        svc = ExitPolicy(_cfg(inversion_grace_h="4"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("5"),
            current_stats=make_pair_stats(),  # default has positive spread
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(400),
            inversion_started_at=FROZEN_TIME,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit
        assert d.new_inversion_watermark is None


class TestExitBranchIdentifier:
    """Each rule must set a distinct, stable branch string."""

    def test_hard_stop_loss_branch(self):
        # Loss > 2% threshold -> hard_stop_loss branch.
        pos = _open_pos()
        svc = ExitPolicy(_cfg(hard_stop_loss_pct="0.02"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-50"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "hard_stop_loss"
        assert d.reason is ExitReason.BASIS_DIVERGED  # category

    def test_bleeding_branch(self):
        # Past min_hold + funding_received < 0 -> bleeding branch.
        pos = _open_pos()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("-2"),
            occurred_at=FROZEN_TIME,
        )
        svc = ExitPolicy(_cfg(bleeding_min_hold_h="14"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-2"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=20),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "bleeding_negative_funding"
        assert d.reason is ExitReason.RATE_STOP_LOSS

    def test_funding_inversion_branch(self):
        # current_apr < 0 longer than grace_hours -> funding_inversion.
        pos = _open_pos()
        svc = ExitPolicy(_cfg(inversion_grace_h="1"))
        watermark = FROZEN_TIME  # inversion started at t0
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=_stats_with_inverted_spread(),
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),  # 2h > 1h grace
            position_size_usd=Decimal(400),
            inversion_started_at=watermark,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "funding_inversion"
        assert d.reason is ExitReason.BASIS_DIVERGED  # shares category w/ hard_stop

    def test_avg_apr_below_threshold_branch(self):
        # avg 3d APR fell below min_hold_apr_24h -> spread_decayed branch.
        pos = _open_pos()
        svc = ExitPolicy(_cfg(min_hold_apr="0.5", bleeding_min_hold_h="14"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=_stats_with_low_avg_apr(apr="0.10"),  # 10% < 50%
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=20),  # past min_hold_for_decay
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "avg_apr_below_threshold"
        assert d.reason is ExitReason.SPREAD_DECAYED

    def test_max_hold_branch(self):
        # Hold > max_hold_days, no other rule fires -> max_hold_days branch.
        pos = _open_pos()
        svc = ExitPolicy(_cfg(max_hold_days="2"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("1"),  # tiny profit so no other rule
            current_stats=make_pair_stats(avg_apr_3d="2.0"),  # high avg, no decay
            alternatives=(),
            now=FROZEN_TIME + timedelta(days=3),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "max_hold_days"
        assert d.reason is ExitReason.MAX_HOLD_EXCEEDED

    def test_hold_decision_has_no_branch(self):
        # No rule fires -> branch is None (back-compat for hold path).
        pos = _open_pos()
        svc = ExitPolicy(_cfg())
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=make_pair_stats(avg_apr_3d="2.0"),
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=1),
            position_size_usd=Decimal(400),
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit
        assert d.branch is None
        assert d.reason is None


class TestCapitalWeightedOppCostFallback:
    """opp_cost branch fires for vol-sized small positions whose symbol is filtered out of
    `alternatives` (score < min_entry_score, or liquidity fail).
    """

    def _alt(self, symbol: str, score: str):
        from bot.domain.entities.opportunity import ScoredOpportunity

        return ScoredOpportunity(
            stats=make_pair_stats(symbol=symbol, stability_3d="0.9", avg_apr_3d="3.0"),
            score=Ratio.from_fraction(score),
            persistence_score=Ratio.from_fraction("0.9"),
            breakeven_score=Ratio.from_fraction("0.7"),
            magnitude_score=Ratio.from_fraction("0.6"),
            streak_score=Ratio.from_fraction("0.5"),
            entry_penalty=Ratio.zero(),
            breakeven_hours=Decimal(12),
            expected_daily_funding=Money.usd("1"),
        )

    def test_cycles_stuck_small_when_score_filtered_out(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-0.5"),  # losing - legacy gate would block
            current_stats=make_pair_stats(avg_apr_3d="2.0"),  # avg high so spread_decayed doesn't fire
            alternatives=(self._alt("ETHUSDT", "0.8"),),  # different symbol -> current_score=None
            now=FROZEN_TIME + timedelta(hours=20),
            position_size_usd=Decimal(40000),  # target -> ratio = 6000/40000 = 0.15
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "opportunity_cost"
        assert d.reason is ExitReason.SPREAD_DECAYED

    def test_does_not_cycle_full_size_when_score_filtered_out(self):
        pos = _open_pos()
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0.3"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-0.5"),
            current_stats=make_pair_stats(avg_apr_3d="2.0"),
            alternatives=(self._alt("ETHUSDT", "0.8"),),
            now=FROZEN_TIME + timedelta(hours=20),
            position_size_usd=Decimal(6000),  # ratio = 1.0
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit  # stays put - full-size, score-filter is transient

    def test_legacy_behaviour_when_power_zero(self):
        # With weighting disabled (power=0), a small-size position whose symbol
        # is filtered out should still hold (legacy semantics).
        pos = _open_pos()
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-0.5"),
            current_stats=make_pair_stats(avg_apr_3d="2.0"),
            alternatives=(self._alt("ETHUSDT", "0.8"),),
            now=FROZEN_TIME + timedelta(hours=20),
            position_size_usd=Decimal(40000),  # ratio 0.15 - would qualify if power>0
            inversion_started_at=None,
        )
        d = svc.evaluate(tick)
        assert not d.should_exit  # power=0 disables the fallback


class TestOppCostMinHold:
    """#4b: the opportunity-cost exit is gated by a minimum hold - don't churn a fresh position out for
    a marginally-better alternative before it has had time to collect funding.
    """

    def _alt(self, symbol: str, score: str):
        from bot.domain.entities.opportunity import ScoredOpportunity

        return ScoredOpportunity(
            stats=make_pair_stats(symbol=symbol, stability_3d="0.9", avg_apr_3d="3.0"),
            score=Ratio.from_fraction(score),
            persistence_score=Ratio.from_fraction("0.9"),
            breakeven_score=Ratio.from_fraction("0.7"),
            magnitude_score=Ratio.from_fraction("0.6"),
            streak_score=Ratio.from_fraction("0.5"),
            entry_penalty=Ratio.zero(),
            breakeven_hours=Decimal(12),
            expected_daily_funding=Money.usd("1"),
        )

    def _tick(self, pos, hold_h: int):
        return ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("-0.5"),
            current_stats=make_pair_stats(avg_apr_3d="2.0"),  # high avg -> spread_decayed silent
            alternatives=(self._alt("ETHUSDT", "0.8"),),
            now=FROZEN_TIME + timedelta(hours=hold_h),
            position_size_usd=Decimal(40000),  # ratio 0.15 -> weighted fallback path
            inversion_started_at=None,
        )

    def test_fires_when_hold_at_or_above_min(self):
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0.3", opp_cost_min_hold_h="8"))
        d = svc.evaluate(self._tick(_open_pos(), hold_h=20))
        assert d.should_exit
        assert d.branch == "opportunity_cost"
        assert d.reason is ExitReason.SPREAD_DECAYED

    def test_blocked_when_hold_below_min(self):
        # hold 2h < min 8h -> opp_cost suppressed; nothing else fires this
        # early.
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0.3", opp_cost_min_hold_h="8"))
        d = svc.evaluate(self._tick(_open_pos(), hold_h=2))
        assert not d.should_exit

    def test_default_zero_is_legacy_no_gate(self):
        # min_hold=0 -> opp_cost fires even at a 2h hold (legacy behaviour).
        svc = ExitPolicy(_cfg(opp_cost_size_weight_power="0.3", opp_cost_min_hold_h="0"))
        d = svc.evaluate(self._tick(_open_pos(), hold_h=2))
        assert d.should_exit
        assert d.branch == "opportunity_cost"


class TestPreLiqBranchFollowsTheModel:
    """The branch recorded on the trade is the margin model's own name."""

    def test_cross_model_status_is_recorded_as_venue_margin_pre_liq(self):
        from bot.domain.services.liquidation_policy import CrossMarginPolicy

        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.01"))
        venues = {
            "aster": policy.evaluate_venue(exchange="aster", equity=Decimal("435"), leg_notionals=[Decimal("435")]),
            "binance": policy.evaluate_venue(
                exchange="binance", equity=Decimal("100"), leg_notionals=[Decimal("435")]
            ),
        }
        status = policy.evaluate(
            long_exchange="aster",
            short_exchange="binance",
            long_entry=Decimal("1"),
            short_entry=Decimal("1"),
            long_price_now=Decimal("1.45"),
            short_price_now=Decimal("1.45"),
            qty_abs=Decimal("300"),
            venues=venues,
        )
        pos = _open_pos()
        svc = ExitPolicy(_cfg(margin_pre_liq_threshold="0.4"))
        tick = ExitTick(
            position=pos,
            unrealized_pnl=Money.usd("0"),
            current_stats=None,
            alternatives=(),
            now=FROZEN_TIME + timedelta(hours=2),
            position_size_usd=Decimal(250),
            inversion_started_at=None,
            margin_status=status,
        )
        d = svc.evaluate(tick)
        assert d.should_exit
        assert d.branch == "venue_margin_pre_liq"
        assert d.reason is ExitReason.BASIS_DIVERGED

    def test_threshold_is_readable_by_the_use_case(self):
        assert ExitPolicy(_cfg(margin_pre_liq_threshold="0.4")).margin_pre_liq_fraction == Decimal("0.4")
        assert ExitPolicy(_cfg()).margin_pre_liq_fraction == Decimal(0)
