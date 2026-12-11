"""Tests for LiquidationPolicy domain service - pure margin math."""

from decimal import Decimal

import pytest

from bot.domain.services.liquidation_policy import CrossMarginPolicy, LiquidationPolicy


class TestComputeLeg:
    def test_no_loss_at_entry_price(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.00"),
            qty_abs=Decimal("600"),
            is_long=True,
        )
        assert leg.unrealized_loss == Decimal(0)
        assert leg.margin_ratio == Decimal(1)
        assert not leg.is_liquidated

    def test_long_loss_on_price_drop(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("0.90"),
            qty_abs=Decimal("600"),
            is_long=True,
        )
        assert leg.unrealized_loss == Decimal("60")  # 0.10 * 600
        assert leg.initial_margin == Decimal("200")  # 1.00 * 600 / 3
        assert not leg.is_liquidated

    def test_short_loss_on_price_pump(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.10"),
            qty_abs=Decimal("600"),
            is_long=False,
        )
        assert leg.unrealized_loss == Decimal("60")
        assert not leg.is_liquidated

    def test_long_liquidated_at_50pct_crash(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("0.50"),
            qty_abs=Decimal("600"),
            is_long=True,
        )
        assert leg.unrealized_loss == Decimal("300")
        assert leg.is_liquidated

    def test_short_liquidated_at_50pct_pump(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.50"),
            qty_abs=Decimal("600"),
            is_long=False,
        )
        assert leg.is_liquidated

    def test_liq_price_at_3x(self):
        """Liquidation price ~ entry +/- 33% at 3x leverage."""
        policy = LiquidationPolicy(leverage=Decimal("3"))
        long = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.00"),
            qty_abs=Decimal("600"),
            is_long=True,
        )
        # liq_price = 1.00 - (200 * 0.995) / 600 = 1.00 - 0.3317 = 0.6683
        assert Decimal("0.66") < long.liquidation_price < Decimal("0.67")

        short = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.00"),
            qty_abs=Decimal("600"),
            is_long=False,
        )
        # liq_price = 1.00 + 0.3317 = 1.3317
        assert Decimal("1.33") < short.liquidation_price < Decimal("1.34")


class TestEvaluate:
    def test_both_healthy(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        status = policy.evaluate(
            long_entry=Decimal("1.00"),
            short_entry=Decimal("1.00"),
            long_price_now=Decimal("1.00"),
            short_price_now=Decimal("1.00"),
            qty_abs=Decimal("600"),
        )
        assert not status.is_any_liquidated
        assert status.liquidated_side is None
        assert status.min_ratio == Decimal(1)

    def test_short_liquidated(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        status = policy.evaluate(
            long_entry=Decimal("1.00"),
            short_entry=Decimal("1.00"),
            long_price_now=Decimal("1.50"),
            short_price_now=Decimal("1.50"),
            qty_abs=Decimal("600"),
        )
        assert status.is_any_liquidated
        assert status.liquidated_side == "short"
        assert not status.long_leg.is_liquidated

    def test_long_liquidated(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        status = policy.evaluate(
            long_entry=Decimal("1.00"),
            short_entry=Decimal("1.00"),
            long_price_now=Decimal("0.50"),
            short_price_now=Decimal("0.50"),
            qty_abs=Decimal("600"),
        )
        assert status.liquidated_side == "long"


class TestLeverageSensitivity:
    """Higher leverage -> narrower margin -> easier liquidation."""

    def test_10x_liquidates_at_12pct(self):
        policy = LiquidationPolicy(leverage=Decimal("10"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.12"),
            qty_abs=Decimal("600"),
            is_long=False,
        )
        assert leg.is_liquidated

    def test_1x_survives_at_90pct(self):
        policy = LiquidationPolicy(leverage=Decimal("1"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.90"),
            qty_abs=Decimal("600"),
            is_long=False,
        )
        assert not leg.is_liquidated

    def test_invalid_leverage_raises(self):
        with pytest.raises(ValueError, match="positive"):
            LiquidationPolicy(leverage=Decimal("0"))


class TestRAVEScenario:
    def test_short_liquidated_early(self):
        policy = LiquidationPolicy(leverage=Decimal("3"))
        qty = Decimal("600") / Decimal("0.65")
        leg = policy.compute_leg(
            entry_price=Decimal("0.65"),
            current_price=Decimal("0.90"),
            qty_abs=qty,
            is_long=False,
        )
        assert leg.is_liquidated


class TestPerLegLeverage:
    """Per-leg leverage override (pre_liq defect-1 fix): the actual leg leverage governs the isolated
    margin, not a single config leverage.
    """

    def test_compute_leg_override_beats_construction_leverage(self):
        # construction lev=1 would say margin=full notional; the leg is really
        # at 4x -> margin is a quarter, so it's much closer to liquidation.
        policy = LiquidationPolicy(leverage=Decimal("1"))
        leg = policy.compute_leg(
            entry_price=Decimal("1.00"),
            current_price=Decimal("1.00"),
            qty_abs=Decimal("600"),
            is_long=True,
            leverage=Decimal("4"),
        )
        assert leg.initial_margin == Decimal("150")  # 600 / 4, not 600 / 1

    def test_evaluate_uses_per_leg_leverage(self):
        policy = LiquidationPolicy(leverage=Decimal("1"))
        status = policy.evaluate(
            long_entry=Decimal("1.00"),
            short_entry=Decimal("1.00"),
            long_price_now=Decimal("1.00"),
            short_price_now=Decimal("1.00"),
            qty_abs=Decimal("600"),
            long_leverage=Decimal("4"),
            short_leverage=Decimal("2"),
        )
        assert status.long_leg.initial_margin == Decimal("150")  # 600 / 4
        assert status.short_leg.initial_margin == Decimal("300")  # 600 / 2

    def test_evaluate_defaults_to_construction_leverage(self):
        # backward compat: no per-leg leverage -> construction leverage used
        policy = LiquidationPolicy(leverage=Decimal("3"))
        status = policy.evaluate(
            long_entry=Decimal("1.00"),
            short_entry=Decimal("1.00"),
            long_price_now=Decimal("1.00"),
            short_price_now=Decimal("1.00"),
            qty_abs=Decimal("600"),
        )
        assert status.long_leg.initial_margin == Decimal("200")  # 600 / 3

    def test_invalid_per_leg_leverage_raises(self):
        policy = LiquidationPolicy(leverage=Decimal("1"))
        with pytest.raises(ValueError, match="positive"):
            policy.compute_leg(
                entry_price=Decimal("1.00"),
                current_price=Decimal("1.00"),
                qty_abs=Decimal("600"),
                is_long=True,
                leverage=Decimal("0"),
            )


# Cross model


class TestCrossMarginPolicyVenue:
    """A venue account: equity against the maintenance line of our whole book there."""

    def test_rate_fallback_when_the_venue_reports_no_maintenance(self):
        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.02"))
        venue = policy.evaluate_venue(exchange="aster", equity=Decimal("1800"), leg_notionals=[Decimal(300)] * 5)
        assert venue.notional == Decimal(1500)
        assert venue.maintenance == Decimal("30")  # 2% of 1500
        assert venue.maintenance_source == "rate"
        assert venue.cushion == Decimal("1770")
        assert venue.margin_ratio == Decimal("1.18")
        assert not venue.is_liquidated

    def test_the_venue_s_own_maintenance_wins_over_the_rate(self):
        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.02"))
        venue = policy.evaluate_venue(
            exchange="hyperliquid",
            equity=Decimal("400"),
            leg_notionals=[Decimal(300)],
            venue_maintenance=Decimal("50"),  # a 3x-max asset: 1/6 of notional
        )
        assert venue.maintenance == Decimal("50")
        assert venue.maintenance_source == "venue"
        assert venue.margin_ratio == Decimal("350") / Decimal("300")

    def test_nothing_open_means_nothing_to_liquidate(self):
        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.02"))
        venue = policy.evaluate_venue(exchange="okx", equity=Decimal("500"), leg_notionals=[])
        assert venue.margin_ratio == Decimal(1)
        assert not venue.is_liquidated

    def test_past_the_line_reads_zero_not_negative(self):
        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.02"))
        venue = policy.evaluate_venue(exchange="gate", equity=Decimal("2"), leg_notionals=[Decimal(300)])
        assert venue.cushion < 0
        assert venue.margin_ratio == Decimal(0)
        assert venue.is_liquidated

    def test_maintenance_rate_must_be_a_fraction(self):
        with pytest.raises(ValueError, match="maintenance_rate"):
            CrossMarginPolicy(maintenance_rate=Decimal("1"))
        with pytest.raises(ValueError, match="maintenance_rate"):
            CrossMarginPolicy(maintenance_rate=Decimal("-0.1"))
        assert CrossMarginPolicy(maintenance_rate=Decimal("0.005")).maintenance_rate == Decimal("0.005")


class TestCrossMarginPolicyPosition:
    """Both legs through their venues: only the leg draining an account reports its ratio."""

    @staticmethod
    def _venues(*, long_equity: str, short_equity: str, qty: str = "300", long_mark: str = "1", short_mark: str = "1"):
        policy = CrossMarginPolicy(maintenance_rate=Decimal("0.01"))
        return policy, {
            "aster": policy.evaluate_venue(
                exchange="aster", equity=Decimal(long_equity), leg_notionals=[Decimal(qty) * Decimal(long_mark)]
            ),
            "binance": policy.evaluate_venue(
                exchange="binance", equity=Decimal(short_equity), leg_notionals=[Decimal(qty) * Decimal(short_mark)]
            ),
        }

    def _evaluate(self, policy, venues, *, long_now: str, short_now: str):
        return policy.evaluate(
            long_exchange="aster",
            short_exchange="binance",
            long_entry=Decimal("1"),
            short_entry=Decimal("1"),
            long_price_now=Decimal(long_now),
            short_price_now=Decimal(short_now),
            qty_abs=Decimal("300"),
            venues=venues,
        )

    def test_short_pump_drains_its_venue_and_only_that_leg_reports_it(self):
        policy, venues = self._venues(long_equity="435", short_equity="165", short_mark="1.45", long_mark="1.45")
        status = self._evaluate(policy, venues, long_now="1.45", short_now="1.45")
        assert status is not None
        assert status.short_leg.is_losing
        assert status.short_leg.unrealized_pnl == Decimal("-135")
        assert status.short_leg.margin_ratio == venues["binance"].margin_ratio
        assert status.short_leg.margin_ratio < Decimal("0.4")
        # The long made +45% on aster; it backs that account and reports 1.
        assert not status.long_leg.is_losing
        assert status.long_leg.margin_ratio == Decimal(1)
        assert status.min_ratio == status.short_leg.margin_ratio
        assert status.endangered_venue == "binance"
        assert status.exit_branch == "venue_margin_pre_liq"

    def test_long_dump_at_1x_never_reaches_the_line(self):
        # The isolated model fired here ("leg moved 60%"); a long at 1x cannot
        # be liquidated: equity and notional shrink together.
        policy, venues = self._venues(long_equity="120", short_equity="480", long_mark="0.4", short_mark="0.4")
        status = self._evaluate(policy, venues, long_now="0.4", short_now="0.4")
        assert status is not None
        assert status.long_leg.is_losing
        assert status.long_leg.margin_ratio > Decimal("0.9")
        assert status.min_ratio > Decimal("0.9")

    def test_a_winning_leg_on_a_drained_venue_holds(self):
        # binance is thin because of SOME OTHER leg; this position's short
        # there is winning, so it is not the one to close.
        policy, venues = self._venues(long_equity="300", short_equity="20")
        status = self._evaluate(policy, venues, long_now="1.1", short_now="0.9")
        assert status is not None
        assert venues["binance"].margin_ratio < Decimal("0.1")
        assert status.short_leg.margin_ratio == Decimal(1)
        assert status.min_ratio == Decimal(1)
        assert status.endangered_venue is None

    def test_an_unread_venue_means_no_reading(self):
        policy, venues = self._venues(long_equity="300", short_equity="300")
        del venues["binance"]
        assert self._evaluate(policy, venues, long_now="1", short_now="1") is None


def test_isolated_status_names_its_branch():
    policy = LiquidationPolicy(leverage=Decimal("1"))
    status = policy.evaluate(
        long_entry=Decimal("1"),
        short_entry=Decimal("1"),
        long_price_now=Decimal("1"),
        short_price_now=Decimal("1"),
        qty_abs=Decimal("100"),
    )
    assert status.exit_branch == "margin_pre_liq"
    assert status.min_ratio == Decimal(1)
