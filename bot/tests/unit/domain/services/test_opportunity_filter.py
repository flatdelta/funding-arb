from __future__ import annotations

from decimal import Decimal

from bot.domain.services.config import FilterConfig
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.symbol import Symbol
from bot.tests.unit.domain.entities._builders import make_pair, make_pair_stats


def _cfg(
    min_history_h: str = "24",
    min_apr: str = "2.0",
    min_stability: str = "0.6",
    max_entry_neg_pct: str = "-0.1",
    max_spread_decay_4h: str = "1",
    current_vs_avg_min_ratio: str = "0",
    max_apr: str | None = None,
    max_funding_asymmetry_ratio: str | None = None,
    quantized_min_apr: str | None = None,
    quantized_venues: frozenset[str] | None = None,
) -> FilterConfig:
    return FilterConfig(
        min_rate_history_hours=Decimal(min_history_h),
        min_avg_spread_3d_apr=AnnualRate.from_fraction(min_apr),
        min_rate_stability_3d=Ratio.from_fraction(min_stability),
        max_entry_spread_pct=SlippagePct.from_percent(max_entry_neg_pct),
        max_spread_decay_4h=Ratio(Decimal(max_spread_decay_4h)),
        current_vs_avg_min_ratio=Decimal(current_vs_avg_min_ratio),
        max_avg_spread_3d_apr=AnnualRate.from_fraction(max_apr) if max_apr is not None else None,
        max_funding_asymmetry_ratio=(
            Decimal(max_funding_asymmetry_ratio) if max_funding_asymmetry_ratio is not None else None
        ),
        quantized_funding_min_apr=(
            AnnualRate.from_fraction(quantized_min_apr) if quantized_min_apr is not None else AnnualRate(Decimal(0))
        ),
        quantized_funding_venues=quantized_venues or frozenset(),
    )


class TestFilter:
    def test_passes_good_opportunity(self):
        f = OpportunityFilter(_cfg())
        good = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([good])
        assert len(result) == 1

    def test_rejects_low_stability(self):
        f = OpportunityFilter(_cfg(min_stability="0.85"))
        bad = make_pair_stats(stability_3d="0.5")
        result = f.apply([bad])
        assert result == []

    def test_rejects_low_apr(self):
        f = OpportunityFilter(_cfg(min_apr="5.0"))
        bad = make_pair_stats(avg_apr_3d="2.0")
        assert f.apply([bad]) == []

    def test_rejects_insufficient_history(self):
        f = OpportunityFilter(_cfg(min_history_h="100"))
        # builder default: data_hours = 72
        bad = make_pair_stats()
        assert f.apply([bad]) == []

    def test_rejects_apr_above_cap(self):
        """max_avg_spread_3d_apr excludes spike-prone delisting/launch events."""
        f = OpportunityFilter(_cfg(min_apr="1.0", max_apr="2.0"))
        too_high = make_pair_stats(stability_3d="0.9", avg_apr_3d="5.0")  # 500% APR
        assert f.apply([too_high]) == []
        ok = make_pair_stats(stability_3d="0.9", avg_apr_3d="1.5")  # 150% APR
        assert len(f.apply([ok])) == 1

    def test_apr_cap_disabled_by_default(self):
        f = OpportunityFilter(_cfg())  # no max_apr set
        very_high = make_pair_stats(stability_3d="0.9", avg_apr_3d="10.0")  # 1000% APR
        assert len(f.apply([very_high])) == 1

    def test_preserves_order(self):
        """Filter does not reorder; ranking is a separate concern."""
        f = OpportunityFilter(_cfg())
        a = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0")
        b = make_pair_stats(stability_3d="0.7", avg_apr_3d="2.5")
        c = make_pair_stats(stability_3d="0.8", avg_apr_3d="2.7")
        result = list(f.apply([a, b, c]))
        assert result == [a, b, c]

    def test_empty_input(self):
        f = OpportunityFilter(_cfg())
        assert list(f.apply([])) == []


class TestDecay4hFilter:
    """spread_decay_4h = 1 - (latest / peak_4h)."""

    def test_disabled_at_threshold_1(self):
        """Default threshold 1.0 should pass everything (decay capped at 1.0)."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="1"))
        heavily_decayed = make_pair_stats(spread_decay_4h="0.95", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([heavily_decayed])
        assert len(result) == 1

    def test_rejects_high_decay(self):
        """Decay 0.8 exceeds threshold 0.74 -- opportunity fading, reject."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.74"))
        fading = make_pair_stats(spread_decay_4h="0.8", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([fading])
        assert result == []

    def test_passes_low_decay(self):
        """Decay 0.3 is well below threshold 0.74 -- healthy, pass."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.74"))
        healthy = make_pair_stats(spread_decay_4h="0.3", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([healthy])
        assert len(result) == 1

    def test_passes_zero_decay(self):
        """Zero decay (no loss from peak) always passes any threshold."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.3"))
        pristine = make_pair_stats(spread_decay_4h="0.0", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([pristine])
        assert len(result) == 1

    def test_boundary_exact_threshold_passes(self):
        """Decay exactly at threshold is not > threshold, so it passes."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.5"))
        borderline = make_pair_stats(spread_decay_4h="0.5", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([borderline])
        assert len(result) == 1

    def test_boundary_just_above_threshold_rejects(self):
        """Decay barely above threshold is rejected."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.5"))
        over = make_pair_stats(spread_decay_4h="0.51", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([over])
        assert result == []

    def test_filters_mixed_batch(self):
        """From a batch of 3, only those with decay <= threshold survive."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.6"))
        a = make_pair_stats(symbol="AUSDT", spread_decay_4h="0.2", stability_3d="0.9", avg_apr_3d="3.0")
        b = make_pair_stats(symbol="BUSDT", spread_decay_4h="0.7", stability_3d="0.9", avg_apr_3d="3.0")
        c = make_pair_stats(symbol="CUSDT", spread_decay_4h="0.5", stability_3d="0.9", avg_apr_3d="3.0")
        result = f.apply([a, b, c])
        assert len(result) == 2
        assert result[0].symbol == Symbol("AUSDT")
        assert result[1].symbol == Symbol("CUSDT")

    def test_most_selective_threshold(self):
        """Threshold 0.3 (from sweep range minimum) -- very selective."""
        f = OpportunityFilter(_cfg(max_spread_decay_4h="0.3"))
        mild_decay = make_pair_stats(spread_decay_4h="0.35", stability_3d="0.9", avg_apr_3d="3.0")
        no_decay = make_pair_stats(spread_decay_4h="0.1", stability_3d="0.9", avg_apr_3d="3.0")
        assert f.apply([mild_decay]) == []
        assert len(f.apply([no_decay])) == 1


class TestCurrentVsAvgFilter:
    """current_vs_avg_min_ratio: reject if current_apr / avg_3d_apr < ratio."""

    # Helper: avg_apr_3d=1.0 (fraction). hourly = desired_ratio / 8760 ratio
    # 0.5 -> hourly ~ 0.0000571 -> APR fraction = 0.5 ratio 0.1 -> hourly ~
    # 0.0000114 -> APR fraction = 0.1

    def test_disabled_at_zero(self):
        """Default ratio=0 should pass everything."""
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0", min_apr="0.01"))
        dead = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly="0.0",
            stability_3d="0.9",
        )
        assert len(f.apply([dead])) == 1

    def test_rejects_dead_rate(self):
        """Current APR = 0 while avg = 100% -> ratio 0.0 < 0.25 -> reject."""
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0.25", min_apr="0.01"))
        dead = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly="0.0",
            stability_3d="0.9",
        )
        assert f.apply([dead]) == []

    def test_passes_healthy_rate(self):
        """Current APR = 50% while avg = 100% -> ratio 0.5 >= 0.25 -> pass."""
        hourly = str(Decimal("0.5") / 8760)
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0.25", min_apr="0.01"))
        healthy = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly=hourly,
            stability_3d="0.9",
        )
        assert len(f.apply([healthy])) == 1

    def test_rejects_ratio_below_threshold(self):
        """Current APR = 10% while avg = 100% -> ratio 0.1 < 0.25 -> reject."""
        hourly = str(Decimal("0.1") / 8760)
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0.25", min_apr="0.01"))
        dying = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly=hourly,
            stability_3d="0.9",
        )
        assert f.apply([dying]) == []

    def test_skips_check_when_current_negative(self):
        """Negative current spread is not caught by this filter (handled by live spread check /
        inversion instead).
        """
        hourly = str(Decimal("-0.1") / 8760)
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0.25", min_apr="0.01"))
        inverted = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly=hourly,
            stability_3d="0.9",
        )
        # Negative current -> skip the ratio check -> pass this filter
        assert len(f.apply([inverted])) == 1

    def test_exact_boundary_passes(self):
        """Ratio exactly at threshold passes (>=, not >)."""
        hourly = str(Decimal("0.25") / 8760)
        f = OpportunityFilter(_cfg(current_vs_avg_min_ratio="0.25", min_apr="0.01"))
        boundary = make_pair_stats(
            avg_apr_3d="1.0",
            current_spread_hourly=hourly,
            stability_3d="0.9",
        )
        assert len(f.apply([boundary])) == 1


class TestFundingAsymmetryFilter:
    """R2: reject when |max_leg| / |min_leg| >= max_funding_asymmetry_ratio."""

    def test_passes_when_ratio_within_threshold(self):
        """2x asymmetry under a 3x threshold -> pass."""
        f = OpportunityFilter(_cfg(max_funding_asymmetry_ratio="3.0"))
        ok = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0")
        assert len(f.apply([ok])) == 1

    def test_rejects_when_ratio_at_or_above_threshold(self):
        """2x asymmetry at a 1.5x threshold -> reject."""
        f = OpportunityFilter(_cfg(max_funding_asymmetry_ratio="1.5"))
        skewed = make_pair_stats(stability_3d="0.9", avg_apr_3d="3.0")
        assert f.apply([skewed]) == []

    def test_rejects_when_one_leg_is_zero(self):
        """min_r=0 with max_r>0 = infinite asymmetry -> reject."""
        f = OpportunityFilter(_cfg(max_funding_asymmetry_ratio="1.5", min_apr="0.01"))
        one_sided = make_pair_stats(
            stability_3d="0.9",
            avg_apr_3d="1.0",
            current_spread_hourly="0.0001",
        )
        assert f.apply([one_sided]) == []

    def test_passes_when_both_legs_zero(self):
        """Both rates zero is not asymmetric - guard does not fire."""
        f = OpportunityFilter(_cfg(max_funding_asymmetry_ratio="1.5", min_apr="0.0"))
        flat = make_pair_stats(
            stability_3d="0.9",
            avg_apr_3d="0.0",
            current_spread_hourly="0.0",
        )
        assert len(f.apply([flat])) == 1


class TestQuantizedFundingBaselineFloor:
    """A leg on a quantized-funding venue (lighter) must be clearly off its baseline grid."""

    _Q = {"quantized_min_apr": "0.15", "quantized_venues": frozenset({"lighter"})}

    def _lighter_long(self, raw_8h: str):  # lighter is the LONG leg
        return make_pair_stats(
            pair=make_pair(long_ex="lighter", short_ex="binance"),
            stability_3d="0.9",
            avg_apr_3d="3.0",
            long_rate=FundingRate.of_raw(raw_8h, interval_hours=8),
            short_rate=FundingRate.of_raw("0.0001", interval_hours=8),
        )

    def test_rejects_lighter_leg_on_baseline(self):
        # raw 9e-5 -> ~9.86% APR < 15% floor -> baseline, reject.
        f = OpportunityFilter(_cfg(**self._Q))
        assert f.apply([self._lighter_long("0.00009")]) == []

    def test_passes_lighter_leg_off_baseline(self):
        # raw 2e-4 -> ~21.9% APR >= 15% floor -> real signal, keep.
        f = OpportunityFilter(_cfg(**self._Q))
        assert len(f.apply([self._lighter_long("0.0002")])) == 1

    def test_catches_lighter_on_short_leg_too(self):
        # symmetry: lighter as the SHORT leg with a baseline rate -> reject.
        f = OpportunityFilter(_cfg(**self._Q))
        p = make_pair_stats(
            pair=make_pair(long_ex="binance", short_ex="lighter"),
            stability_3d="0.9",
            avg_apr_3d="3.0",
            long_rate=FundingRate.of_raw("0.0001", interval_hours=8),
            short_rate=FundingRate.of_raw("0.00003", interval_hours=8),  # ~3.3% APR
        )
        assert f.apply([p]) == []

    def test_ignores_non_quantized_venue_with_low_funding(self):
        # binance/okx leg with a tiny rate is not gated - only quantized venues.
        f = OpportunityFilter(_cfg(**self._Q))
        p = make_pair_stats(
            pair=make_pair(long_ex="binance", short_ex="okx"),
            stability_3d="0.9",
            avg_apr_3d="3.0",
            long_rate=FundingRate.of_raw("0.00001", interval_hours=8),  # ~1.1% APR
            short_rate=FundingRate.of_raw("0.0001", interval_hours=8),
        )
        assert len(f.apply([p])) == 1

    def test_disabled_when_floor_zero(self):
        # floor 0 (default) -> gate off, lighter baseline passes.
        f = OpportunityFilter(_cfg(quantized_venues=frozenset({"lighter"})))
        assert len(f.apply([self._lighter_long("0.00009")])) == 1

    def test_disabled_when_no_quantized_venues(self):
        # floor set but empty venue set -> gate off (e.g. backtester not wired).
        f = OpportunityFilter(_cfg(quantized_min_apr="0.15"))
        assert len(f.apply([self._lighter_long("0.00009")])) == 1


class TestDenominationMismatch:
    """The same token quoted in different denominations on two venues is two instruments, not a spread."""

    def test_thousand_fold_price_gap_is_rejected(self) -> None:
        pair = make_pair_stats(long_price="0.000001", short_price="802.41")

        assert OpportunityFilter(_cfg())._reject_reason(pair) == "leg_price_mismatch"

    def test_rejection_precedes_every_other_rule(self) -> None:
        # Such a pair also fails the spread and history checks, but those
        # reasons would send an operator hunting the wrong problem.
        pair = make_pair_stats(long_price="0.000001", short_price="802.41", stability_3d="0.0", avg_apr_3d="0.0")

        assert OpportunityFilter(_cfg())._reject_reason(pair) == "leg_price_mismatch"

    def test_a_normal_pair_is_untouched(self) -> None:
        # Real legs quote within a few percent; the guard must never be the
        # reason a tradable pair is skipped.
        pair = make_pair_stats(long_price="0.24891", short_price="0.25123", stability_3d="0.9", avg_apr_3d="3.0")

        assert OpportunityFilter(_cfg())._reject_reason(pair) is None

    def test_wide_but_plausible_gap_is_untouched(self) -> None:
        # 4x is absurd for a basis yet still under the guard: the threshold is
        # deliberately loose so it only ever catches denomination errors, never
        # a violent but real dislocation.
        pair = make_pair_stats(long_price="1.0", short_price="4.0", stability_3d="0.9", avg_apr_3d="3.0")

        assert OpportunityFilter(_cfg())._reject_reason(pair) != "leg_price_mismatch"
