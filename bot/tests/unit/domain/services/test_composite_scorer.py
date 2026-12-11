from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import FeeSchedule, ScoringConfig, ScoringWeights
from bot.domain.value_objects.percentages import (
    AnnualRate,
    FeeRate,
    Ratio,
    SlippagePct,
)
from bot.tests.unit.domain.entities._builders import make_pair_stats


def _weights(
    persistence: str = "0.3",
    breakeven: str = "0.3",
    magnitude: str = "0.25",
    streak: str = "0.1",
    entry_penalty: str = "0.1",
) -> ScoringWeights:
    return ScoringWeights(
        w_persistence=Ratio.from_fraction(persistence),
        w_breakeven=Ratio.from_fraction(breakeven),
        w_magnitude=Ratio.from_fraction(magnitude),
        w_streak=Ratio.from_fraction(streak),
        w_entry_penalty=Ratio.from_fraction(entry_penalty),
    )


def _cfg(
    weights: ScoringWeights | None = None,
    breakeven_max_h: str = "48",
    magnitude_scale_apr_pct: str = "500",
    streak_sat_h: str = "48",
    max_entry_neg_pct: str = "-0.5",
    max_leg_interval_penalty_weight: str = "0",
    max_leg_interval_penalty_signed: bool = False,
) -> ScoringConfig:
    return ScoringConfig(
        weights=weights or _weights(),
        breakeven_max_hours=Decimal(breakeven_max_h),
        magnitude_scale_apr=AnnualRate.from_percent(magnitude_scale_apr_pct),
        streak_saturation_hours=Decimal(streak_sat_h),
        max_entry_spread_pct=SlippagePct.from_percent(max_entry_neg_pct),
        max_leg_interval_penalty_weight=Decimal(max_leg_interval_penalty_weight),
        max_leg_interval_penalty_signed=max_leg_interval_penalty_signed,
    )


def _fees(maker_bps: int = 2, taker_bps: int = 5) -> FeeSchedule:
    return FeeSchedule(
        maker=FeeRate.from_bps(maker_bps),
        taker=FeeRate.from_bps(taker_bps),
    )


class TestScoring:
    def test_score_is_in_unit_range(self):
        scorer = CompositeScorer(_cfg())
        stats = make_pair_stats()
        opp = scorer.score(
            stats,
            long_fees=_fees(),
            short_fees=_fees(),
            notional_usd=Decimal(400),
        )
        assert 0 <= opp.score.fraction <= 1

    def test_perfect_stats_give_high_score(self):
        """High stability + high magnitude + no entry cost -> near 1."""
        stats = make_pair_stats(
            stability_3d="1.0",
            avg_apr_3d="5.0",
            liquidity="1.0",
        )
        # positive entry basis (we actually earn at entry).
        from bot.domain.entities.pair_stats import PairStats

        s = PairStats(**{**_as_dict(stats), "entry_basis": SlippagePct.from_percent("0.05")})
        scorer = CompositeScorer(_cfg())
        opp = scorer.score(
            s,
            long_fees=_fees(),
            short_fees=_fees(),
            notional_usd=Decimal(400),
        )
        assert opp.score.fraction > Decimal("0.8")

    def test_bad_stability_gives_low_score(self):
        stats = make_pair_stats(stability_3d="0.0", avg_apr_3d="0.1")
        scorer = CompositeScorer(_cfg())
        opp = scorer.score(
            stats,
            long_fees=_fees(),
            short_fees=_fees(),
            notional_usd=Decimal(400),
        )
        assert opp.score.fraction < Decimal("0.5")

    def test_negative_entry_basis_applies_penalty(self):
        good = make_pair_stats(stability_3d="0.8", avg_apr_3d="3.0")
        from bot.domain.entities.pair_stats import PairStats

        bad = PairStats(**{**_as_dict(good), "entry_basis": SlippagePct.from_percent("-0.4")})

        scorer = CompositeScorer(_cfg())
        opp_good = scorer.score(good, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        opp_bad = scorer.score(bad, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert opp_bad.score.fraction < opp_good.score.fraction

    def test_liquidity_multiplier_effect(self):
        good_liq = make_pair_stats(liquidity="1.0")
        poor_liq = make_pair_stats(liquidity="0.5")
        scorer = CompositeScorer(_cfg())
        opp_good = scorer.score(good_liq, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        opp_poor = scorer.score(poor_liq, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        # ratio roughly ~ liquidity multiplier
        assert opp_poor.score.fraction < opp_good.score.fraction

    def test_components_are_all_in_unit_range(self):
        scorer = CompositeScorer(_cfg())
        stats = make_pair_stats()
        opp = scorer.score(stats, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert 0 <= opp.persistence_score.fraction <= 1
        assert 0 <= opp.breakeven_score.fraction <= 1
        assert 0 <= opp.magnitude_score.fraction <= 1
        assert 0 <= opp.streak_score.fraction <= 1
        assert 0 <= opp.entry_penalty.fraction <= 1

    def test_zero_rate_gives_sentinel_breakeven(self):
        """avg_apr_3d = 0 means spread is flat - breakeven is infinite (9999h)."""
        stats = make_pair_stats(avg_apr_3d="0.0")
        scorer = CompositeScorer(_cfg())
        opp = scorer.score(stats, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert opp.breakeven_hours == Decimal(9999)
        assert opp.breakeven_score.fraction == Decimal(0)


class TestMaxLegIntervalPenalty:
    @staticmethod
    def _stats_with_intervals(long_iv: int, short_iv: int):
        from bot.domain.entities.pair_stats import PairStats
        from bot.domain.value_objects.funding_rate import FundingRate
        from bot.domain.value_objects.spread import Spread

        base = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="1.0")
        long_rate = FundingRate.of_raw(str(Decimal("0.00005") * long_iv), interval_hours=long_iv)
        short_rate = FundingRate.of_raw(str(Decimal("0.0001") * short_iv), interval_hours=short_iv)
        spread = Spread(long_rate=long_rate, short_rate=short_rate)
        return PairStats(**{**_as_dict(base), "current_spread": spread})

    def test_penalty_disabled_by_default(self):
        # Two pairs identical except for funding intervals -> same score when
        s_1h = self._stats_with_intervals(1, 1)
        s_8h = self._stats_with_intervals(8, 8)
        scorer = CompositeScorer(_cfg())  # weight=0
        o_1h = scorer.score(s_1h, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_8h = scorer.score(s_8h, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_1h.score.fraction == o_8h.score.fraction

    def test_penalty_lowers_8h_pair_score(self):
        s_1h = self._stats_with_intervals(1, 1)
        s_8h = self._stats_with_intervals(8, 8)
        scorer = CompositeScorer(_cfg(max_leg_interval_penalty_weight="0.1"))
        o_1h = scorer.score(s_1h, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_8h = scorer.score(s_8h, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_8h.score.fraction < o_1h.score.fraction

    def test_penalty_uses_max_of_legs(self):
        # 8h x 1h should be penalised same as 8h x 8h (max(long, short)=8 in both).
        s_8x1 = self._stats_with_intervals(8, 1)
        s_8x8 = self._stats_with_intervals(8, 8)
        scorer = CompositeScorer(_cfg(max_leg_interval_penalty_weight="0.1"))
        o_8x1 = scorer.score(s_8x1, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_8x8 = scorer.score(s_8x8, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_8x1.score.fraction == o_8x8.score.fraction


class TestMaxLegIntervalPenaltySigned:
    @staticmethod
    def _stats_with_rates(long_iv, short_iv, long_rate_raw_per_iv, short_rate_raw_per_iv):
        from bot.domain.entities.pair_stats import PairStats
        from bot.domain.value_objects.funding_rate import FundingRate
        from bot.domain.value_objects.spread import Spread

        base = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="1.0")
        long_rate = FundingRate.of_raw(long_rate_raw_per_iv, interval_hours=long_iv)
        short_rate = FundingRate.of_raw(short_rate_raw_per_iv, interval_hours=short_iv)
        spread = Spread(long_rate=long_rate, short_rate=short_rate)
        return PairStats(**{**_as_dict(base), "current_spread": spread})

    def test_signed_penalty_zero_when_signs_are_friendly(self):
        # Long-slow + long_rate > 0 (we'd pay at tick) + short-fast + short_rate > 0:
        # variant (b) sees no "bad" leg -> zero penalty.
        s = self._stats_with_rates(
            long_iv=8, short_iv=1, long_rate_raw_per_iv="0.0008", short_rate_raw_per_iv="0.0001"
        )
        scorer_a = CompositeScorer(_cfg(max_leg_interval_penalty_weight="0.1"))
        scorer_b = CompositeScorer(
            _cfg(max_leg_interval_penalty_weight="0.1", max_leg_interval_penalty_signed=True),
        )
        o_a = scorer_a.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_b = scorer_b.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_b.score.fraction > o_a.score.fraction

    def test_signed_penalty_full_when_short_leg_is_slow_earn(self):
        # Long-fast + short-slow + both positive -> variant (b) penalises the
        # short leg (we receive there -> tick-miss = lost income).
        s = self._stats_with_rates(
            long_iv=1, short_iv=8, long_rate_raw_per_iv="0.0001", short_rate_raw_per_iv="0.0008"
        )
        scorer_a = CompositeScorer(_cfg(max_leg_interval_penalty_weight="0.1"))
        scorer_b = CompositeScorer(
            _cfg(max_leg_interval_penalty_weight="0.1", max_leg_interval_penalty_signed=True),
        )
        o_a = scorer_a.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_b = scorer_b.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_b.score.fraction == o_a.score.fraction

    def test_signed_penalty_swap_direction_changes_outcome(self):
        s_a = self._stats_with_rates(
            long_iv=8, short_iv=1, long_rate_raw_per_iv="0.0008", short_rate_raw_per_iv="0.0001"
        )
        s_b = self._stats_with_rates(
            long_iv=1, short_iv=8, long_rate_raw_per_iv="0.0001", short_rate_raw_per_iv="0.0008"
        )
        scorer_b = CompositeScorer(
            _cfg(max_leg_interval_penalty_weight="0.1", max_leg_interval_penalty_signed=True),
        )
        o_a = scorer_b.score(s_a, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_b = scorer_b.score(s_b, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_a.score.fraction > o_b.score.fraction

    def test_signed_default_false_matches_symmetric(self):
        s = self._stats_with_rates(
            long_iv=8, short_iv=8, long_rate_raw_per_iv="0.0008", short_rate_raw_per_iv="0.0008"
        )
        scorer_default = CompositeScorer(_cfg(max_leg_interval_penalty_weight="0.1"))
        scorer_explicit = CompositeScorer(
            _cfg(max_leg_interval_penalty_weight="0.1", max_leg_interval_penalty_signed=False),
        )
        o_d = scorer_default.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        o_e = scorer_explicit.score(s, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(400))
        assert o_d.score.fraction == o_e.score.fraction


class TestExitCostAndExpectedValue:
    """The exit's crossing in breakeven, and the per-candidate EV."""

    @staticmethod
    def _stats(long_bps: str = "7", short_bps: str = "3"):
        from dataclasses import replace

        return replace(make_pair_stats(), long_crossing_bps=Decimal(long_bps), short_crossing_bps=Decimal(short_bps))

    def test_exit_cost_off_by_default_leaves_breakeven_alone(self):
        with_crossing = CompositeScorer(_cfg()).score(
            self._stats(), long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(300)
        )
        without = CompositeScorer(_cfg()).score(
            self._stats("0", "0"), long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(300)
        )
        assert with_crossing.breakeven_hours == without.breakeven_hours
        assert with_crossing.score == without.score

    def test_exit_cost_on_adds_crossing_over_the_hourly_spread(self):
        stats = self._stats()
        base = CompositeScorer(_cfg()).score(stats, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(300))
        cfg = _cfg()
        from dataclasses import replace

        charged = CompositeScorer(replace(cfg, exit_cost_enabled=True)).score(
            stats, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(300)
        )
        hourly = stats.avg_spread_apr_3d.fraction / Decimal(8760)
        assert charged.breakeven_hours - base.breakeven_hours == pytest.approx(Decimal("0.001") / hourly)
        assert charged.breakeven_score.fraction <= base.breakeven_score.fraction

    def test_expected_value_components_add_up(self):
        stats = self._stats()
        opp = CompositeScorer(_cfg(breakeven_max_h="36")).score(
            stats, long_fees=_fees(), short_fees=_fees(), notional_usd=Decimal(300)
        )
        hourly = stats.avg_spread_apr_3d.fraction / Decimal(8760)
        assert opp.ev_horizon_hours == Decimal(36)
        assert opp.ev_funding_usd == hourly * Decimal(36) * Decimal(300)
        assert opp.ev_fees_usd == Decimal("0.0020") * Decimal(300)  # 2 x (5 + 5) bps
        assert opp.ev_exit_usd == Decimal("0.001") * Decimal(300)  # 7 + 3 bps
        assert opp.ev_net_usd == opp.ev_funding_usd - opp.ev_fees_usd - opp.ev_entry_usd - opp.ev_exit_usd


def _as_dict(stats):
    """Small helper: shallow-dict a frozen dataclass."""
    return {f: getattr(stats, f) for f in stats.__dataclass_fields__}
