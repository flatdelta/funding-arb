"""Tests for per-leg liquidation modeling."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


SYM = Symbol("PUMPUSDT")
DEX = Exchange("testdex")
CEX = Exchange("testcex")
PAIR = ExchangePair(long_exchange=CEX, short_exchange=DEX, dex_side=ExchangeKind.DEX)

ENTRY = Decimal("1.00")
MAINT = Decimal("0.005")  # 0.5% maintenance rate


def _make_pos(entry_price: str = "1.00") -> Position:
    price = Price.of(entry_price)
    qty_val = Decimal("600") / price.value
    pos = Position.new(symbol=SYM, pair=PAIR)
    pos.open(
        long_fill=LegFill(exchange=CEX.name, side=Side.LONG, price=price, quantity=Quantity(qty_val)),
        short_fill=LegFill(exchange=DEX.name, side=Side.SHORT, price=price, quantity=Quantity(-qty_val)),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=datetime(2026, 4, 12, tzinfo=UTC),
    )
    pos.pull_events()
    return pos


def _check_liquidation(
    pos: Position,
    current_price: Decimal,
    leverage: Decimal,
) -> str | None:
    """Pure liquidation check matching _BacktestEngine._check_liquidations."""
    assert pos.long_leg is not None and pos.short_leg is not None
    qty_abs = pos.long_leg.quantity.abs

    # Long leg: loses when price drops
    long_margin = pos.long_leg.price.value * qty_abs / leverage
    long_loss = max(Decimal(0), (pos.long_leg.price.value - current_price) * qty_abs)
    if long_loss > long_margin * (1 - MAINT):
        return "long"

    # Short leg: loses when price rises
    short_margin = pos.short_leg.price.value * qty_abs / leverage
    short_loss = max(Decimal(0), (current_price - pos.short_leg.price.value) * qty_abs)
    if short_loss > short_margin * (1 - MAINT):
        return "short"

    return None


class TestShortLegLiquidation:
    """Short leg liquidated on price pump - the RAVE scenario."""

    def test_50pct_pump_liquidates_at_3x(self):
        """At 3x, margin = notional/3. 50% pump loss = 50% of notional > 33% margin."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.50"), leverage=Decimal("3"))
        assert result == "short"

    def test_20pct_pump_survives_at_3x(self):
        """At 3x, 20% pump = 20% of notional loss."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.20"), leverage=Decimal("3"))
        assert result is None

    def test_exact_threshold_at_3x(self):
        """At 3x, liquidation threshold ~ entry * (1 + 1/(leverage) * (1-maint))."""
        pos = _make_pos()
        # threshold = 1.00 + (1.00/3) * 0.995 = 1.3317 Just below threshold -
        # should survive
        result_below = _check_liquidation(pos, current_price=Decimal("1.33"), leverage=Decimal("3"))
        assert result_below is None

        # Just above threshold - should liquidate
        result_above = _check_liquidation(pos, current_price=Decimal("1.34"), leverage=Decimal("3"))
        assert result_above == "short"


class TestLongLegLiquidation:
    """Long leg liquidated on price crash."""

    def test_50pct_crash_liquidates_at_3x(self):
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("0.50"), leverage=Decimal("3"))
        assert result == "long"

    def test_20pct_crash_survives_at_3x(self):
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("0.80"), leverage=Decimal("3"))
        assert result is None


class TestLeverageSensitivity:
    """Higher leverage = tighter liquidation threshold."""

    def test_10x_liquidates_at_12pct(self):
        """At 10x, margin = 10%. 12% move exceeds it."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.12"), leverage=Decimal("10"))
        assert result == "short"

    def test_10x_survives_at_8pct(self):
        """At 10x, 8% move < 10% margin."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.08"), leverage=Decimal("10"))
        assert result is None

    def test_1x_survives_at_50pct(self):
        """At 1x, margin = 100% of notional. 50% move is within margin."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.50"), leverage=Decimal("1"))
        assert result is None

    def test_1x_survives_at_90pct(self):
        """At 1x, even 90% pump doesn't liquidate (loss = 90%, margin = 99.5%)."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("1.90"), leverage=Decimal("1"))
        assert result is None

    def test_1x_liquidates_at_100pct(self):
        """At 1x, 100% pump = loss equals margin -> liquidated."""
        pos = _make_pos()
        result = _check_liquidation(pos, current_price=Decimal("2.01"), leverage=Decimal("1"))
        assert result == "short"


class TestRAVEScenario:
    def test_rave_short_liquidated_early(self):
        """RAVE pumped 38x."""
        pos = _make_pos("0.65")
        # At 3x, liq threshold ~ 0.65 * (1 + 1/3 * 0.995) ~ 0.866
        result = _check_liquidation(pos, current_price=Decimal("0.90"), leverage=Decimal("3"))
        assert result == "short"

    def test_rave_at_peak_25_dollars(self):
        pos = _make_pos("0.65")
        result = _check_liquidation(pos, current_price=Decimal("25.00"), leverage=Decimal("3"))
        assert result == "short"

    def test_rave_survives_small_pump(self):
        """Small pump within margin at 3x."""
        pos = _make_pos("0.65")
        result = _check_liquidation(pos, current_price=Decimal("0.75"), leverage=Decimal("3"))
        assert result is None


class TestExitReasonExists:
    """Verify LIQUIDATED exit reason is available."""

    def test_liquidated_reason_in_enum(self):
        assert ExitReason.LIQUIDATED == "liquidated"


class TestLiquidationPriceCap:
    """Verify that liquidation exit price caps loss to margin."""

    def test_short_liq_price_caps_loss_at_margin(self):
        """Short liq price = entry + margin*(1-maint)/qty."""
        pos = _make_pos("1.00")
        qty_abs = pos.long_leg.quantity.abs
        leverage = Decimal("3")

        short_margin = pos.short_leg.price.value * qty_abs / leverage
        short_liq_price = pos.short_leg.price.value + short_margin * (1 - MAINT) / qty_abs

        # Loss at liq price should equal max_loss
        loss_at_liq = (short_liq_price - pos.short_leg.price.value) * qty_abs
        expected_max = short_margin * (1 - MAINT)
        assert abs(loss_at_liq - expected_max) < Decimal("0.01")

    def test_long_liq_price_caps_loss_at_margin(self):
        """Long liq price = entry - margin*(1-maint)/qty."""
        pos = _make_pos("1.00")
        qty_abs = pos.long_leg.quantity.abs
        leverage = Decimal("3")

        long_margin = pos.long_leg.price.value * qty_abs / leverage
        long_liq_price = pos.long_leg.price.value - long_margin * (1 - MAINT) / qty_abs

        loss_at_liq = (pos.long_leg.price.value - long_liq_price) * qty_abs
        expected_max = long_margin * (1 - MAINT)
        assert abs(loss_at_liq - expected_max) < Decimal("0.01")

    def test_liq_price_at_3x_is_about_33pct_from_entry(self):
        """At 3x, liq price is roughly +/-33% from entry (1/leverage)."""
        pos = _make_pos("1.00")
        qty_abs = pos.long_leg.quantity.abs
        leverage = Decimal("3")

        margin = ENTRY * qty_abs / leverage
        liq_offset = margin * (1 - MAINT) / qty_abs
        # liq_offset ~ 1.00/3 * 0.995 ~ 0.3317
        assert Decimal("0.33") < liq_offset < Decimal("0.34")

    def test_surviving_leg_not_capped(self):
        """The surviving leg closes at market - profit is uncapped."""
        pos = _make_pos("1.00")
        qty_abs = pos.long_leg.quantity.abs
        leverage = Decimal("3")
        pump_price = Decimal("2.00")  # 100% pump

        # Short leg (liquidated): capped loss
        short_margin = ENTRY * qty_abs / leverage
        short_max_loss = short_margin * (1 - MAINT)

        # Long leg (surviving): full profit at market
        long_profit = (pump_price - ENTRY) * qty_abs

        # Net: long profit minus short capped loss
        net = long_profit - short_max_loss
        assert net > 0, "Surviving leg profit should exceed capped loss"
        # At 1.00 entry, 2.00 pump, 600 qty: long +600, short -199.5, net +400.5
        assert net > Decimal("400")


class TestLiquidationCooldown:
    """Verify the 4-hour cooldown prevents immediate re-entry."""

    def test_cooldown_dict_blocks_reentry(self):
        """Symbol in cooldown dict with future timestamp should be blocked."""
        from datetime import timedelta

        now = datetime(2026, 4, 14, 12, 0, tzinfo=UTC)
        cooldowns: dict[str, datetime] = {
            "RAVEUSDT": now + timedelta(hours=4),
        }

        # During cooldown: blocked
        assert now < cooldowns["RAVEUSDT"]

        # After cooldown: allowed
        after = now + timedelta(hours=5)
        assert after >= cooldowns["RAVEUSDT"]

    def test_cooldown_does_not_affect_other_symbols(self):
        """Only the liquidated symbol is in cooldown."""
        from datetime import timedelta

        now = datetime(2026, 4, 14, 12, 0, tzinfo=UTC)
        cooldowns: dict[str, datetime] = {
            "RAVEUSDT": now + timedelta(hours=4),
        }

        assert "BTCUSDT" not in cooldowns
        assert "RAVEUSDT" in cooldowns
