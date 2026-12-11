from __future__ import annotations

from decimal import Decimal

from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import FeeSchedule, FilterConfig
from bot.domain.services.entry_validator import (
    EntryValidator,
    RejectionReason,
)
from bot.domain.value_objects.percentages import (
    AnnualRate,
    FeeRate,
    Ratio,
    SlippagePct,
)
from bot.tests.unit.domain.entities._builders import make_pair_stats
from bot.tests.unit.domain.services.test_composite_scorer import _cfg as _scoring_cfg


def _filter_cfg() -> FilterConfig:
    return FilterConfig(
        min_rate_history_hours=Decimal(24),
        min_avg_spread_3d_apr=AnnualRate.from_fraction("1.5"),
        min_rate_stability_3d=Ratio.from_fraction("0.6"),
        max_entry_spread_pct=SlippagePct.from_percent("-0.1"),
    )


def _fees():
    return FeeSchedule(
        maker=FeeRate.from_bps(2),
        taker=FeeRate.from_bps(5),
    )


def _score(stats):
    return CompositeScorer(_scoring_cfg()).score(
        stats,
        long_fees=_fees(),
        short_fees=_fees(),
        notional_usd=Decimal(400),
    )


def _make_validator(min_score="0.4", min_liq="0.5", basis_tol_pct="0.05"):
    return EntryValidator(
        filter_config=_filter_cfg(),
        min_score=Ratio.from_fraction(min_score),
        min_liquidity=Ratio.from_fraction(min_liq),
        live_basis_slippage_tolerance=SlippagePct.from_percent(basis_tol_pct),
    )


class TestAccept:
    def test_good_opportunity_accepted(self):
        stats = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="0.9")
        opp = _score(stats)
        v = _make_validator()
        d = v.validate(
            opportunity=opp,
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
        assert d.accepted


class TestReject:
    def test_score_below_threshold(self):
        stats = make_pair_stats(stability_3d="0.3", avg_apr_3d="1.0", liquidity="0.5")
        opp = _score(stats)
        v = _make_validator(min_score="0.9")
        d = v.validate(
            opportunity=opp,
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
        assert not d.accepted
        assert d.reason is RejectionReason.SCORE_TOO_LOW

    def test_liquidity_too_low(self):
        """Liquidity below threshold must be rejected - set min_score low so the score gate doesn't
        fire first (EntryValidator checks score before liquidity).
        """
        stats = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="0.3")
        opp = _score(stats)
        v = _make_validator(min_score="0.0", min_liq="0.5")
        d = v.validate(
            opportunity=opp,
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
        assert not d.accepted
        assert d.reason is RejectionReason.LIQUIDITY_TOO_LOW

    def test_live_basis_worse_than_scored(self):
        """Scored basis was -0.02%; live is -0.5% (much worse)."""
        stats = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="0.9")
        # Force scored basis to -0.02%.
        from dataclasses import replace

        stats2 = replace(stats, entry_basis=SlippagePct.from_percent("-0.02"))
        opp = _score(stats2)
        v = _make_validator(basis_tol_pct="0.05")
        d = v.validate(
            opportunity=opp,
            live_entry_basis=SlippagePct.from_percent("-0.5"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
        assert not d.accepted
        assert d.reason is RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED

    def test_spread_too_shallow(self):
        stats = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0", liquidity="0.9")
        opp = _score(stats)
        v = _make_validator()
        d = v.validate(
            opportunity=opp,
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.000001"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
        assert not d.accepted
        assert d.reason is RejectionReason.SPREAD_TOO_SHALLOW
