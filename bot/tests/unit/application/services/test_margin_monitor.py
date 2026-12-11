"""Tests for MarginMonitor - per-leg margin health checker."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.application.services.margin_monitor import MarginMonitor
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


SYM = Symbol("TESTUSDT")
DEX = Exchange("testdex")
CEX = Exchange("testcex")
PAIR = ExchangePair(long_exchange=CEX, short_exchange=DEX, dex_side=ExchangeKind.DEX)


def _make_pos(entry_price: str = "1.00", qty: str = "600") -> Position:
    price = Price.of(entry_price)
    q = Quantity(Decimal(qty) / price.value)
    pos = Position.new(symbol=SYM, pair=PAIR)
    pos.open(
        long_fill=LegFill(exchange=CEX.name, side=Side.LONG, price=price, quantity=q),
        short_fill=LegFill(exchange=DEX.name, side=Side.SHORT, price=price, quantity=Quantity(-q.value)),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=datetime(2026, 4, 12, tzinfo=UTC),
    )
    pos.pull_events()
    return pos


class TestMarginMonitorNoAlert:
    """No alerts when price hasn't moved significantly."""

    def test_no_alert_at_entry_price(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.00"))
        assert alerts == []

    def test_no_alert_at_small_move(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        # 10% move - margin consumed ~30% at 3x, still above 50% threshold
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.10"))
        assert alerts == []


class TestMarginMonitorShortLegAlert:
    """Short leg alert when price pumps beyond threshold."""

    def test_alert_on_20pct_pump_at_3x(self):
        """At 3x, 20% pump -> 60% margin consumed -> below 50% threshold."""
        monitor = MarginMonitor(leverage=Decimal("3"), alert_threshold=Decimal("0.5"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.20"))

        assert len(alerts) == 1
        alert = alerts[0]
        assert alert.leg_side == "short"
        assert alert.exchange == DEX.name
        assert alert.margin_ratio < Decimal("0.5")

    def test_alert_includes_liquidation_price(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.25"))

        assert len(alerts) == 1
        # At 3x: liq_price = entry + margin * 0.995 / qty = 1.00 + 0.3317 ~ 1.33
        assert alerts[0].liquidation_price > Decimal("1.30")
        assert alerts[0].liquidation_price < Decimal("1.40")


class TestMarginMonitorLongLegAlert:
    """Long leg alert when price crashes."""

    def test_alert_on_20pct_crash_at_3x(self):
        monitor = MarginMonitor(leverage=Decimal("3"), alert_threshold=Decimal("0.5"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("0.80"), Price.of("1.00"))

        assert len(alerts) == 1
        assert alerts[0].leg_side == "long"
        assert alerts[0].exchange == CEX.name


class TestMarginMonitorBothLegs:
    """Both legs alert when prices diverge significantly."""

    def test_both_legs_alert_on_extreme_divergence(self):
        """If long crashes and short pumps (shouldn't happen in practice but tests both paths)."""
        monitor = MarginMonitor(leverage=Decimal("3"), alert_threshold=Decimal("0.5"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("0.75"), Price.of("1.25"))

        assert len(alerts) == 2
        legs = {a.leg_side for a in alerts}
        assert legs == {"long", "short"}


class TestMarginMonitorLeverageEffect:
    """Higher leverage triggers alerts sooner."""

    def test_10x_alerts_at_5pct_move(self):
        """At 10x, 5% move -> 50% margin consumed."""
        monitor = MarginMonitor(leverage=Decimal("10"), alert_threshold=Decimal("0.5"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.06"))

        assert len(alerts) == 1
        assert alerts[0].leg_side == "short"

    def test_1x_no_alert_at_40pct_move(self):
        """At 1x, even 40% move only consumes 40% margin - below threshold."""
        monitor = MarginMonitor(leverage=Decimal("1"), alert_threshold=Decimal("0.5"))
        pos = _make_pos("1.00")
        alerts = monitor.check_position(pos, Price.of("1.00"), Price.of("1.40"))

        assert alerts == []


class TestCheckLiquidation:
    """Tests for check_liquidation - detects per-leg liquidation."""

    def test_no_liquidation_at_entry(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        result = monitor.check_liquidation(pos, Price.of("1.00"), Price.of("1.00"))
        assert result is None

    def test_short_leg_liquidated_on_50pct_pump(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        result = monitor.check_liquidation(pos, Price.of("1.00"), Price.of("1.50"))
        assert result is not None
        assert result.liquidated_leg == "short"
        assert result.margin_lost >= Decimal("199")
        assert result.surviving_leg_pnl == Decimal("0")  # long price didn't move

    def test_long_leg_liquidated_on_50pct_crash(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        result = monitor.check_liquidation(pos, Price.of("0.50"), Price.of("1.00"))
        assert result is not None
        assert result.liquidated_leg == "long"

    def test_no_liquidation_within_margin(self):
        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        result = monitor.check_liquidation(pos, Price.of("0.80"), Price.of("1.20"))
        assert result is None

    def test_includes_funding_in_event(self):
        from bot.domain.value_objects.money import Money

        monitor = MarginMonitor(leverage=Decimal("3"))
        pos = _make_pos("1.00")
        pos.accrue_funding(
            exchange=CEX.name, amount=Money(Decimal("5.00")), occurred_at=datetime(2026, 4, 13, tzinfo=UTC)
        )
        pos.pull_events()
        result = monitor.check_liquidation(pos, Price.of("1.00"), Price.of("1.50"))
        assert result is not None
        assert result.funding == Decimal("5.00")
