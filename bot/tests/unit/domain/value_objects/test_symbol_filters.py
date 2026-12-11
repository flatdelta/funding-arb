"""Tests for SymbolFilters value object - pure math, no I/O."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.value_objects.symbol_filters import (
    SymbolFilters,
    combine_restrictive,
)


# floor_quantity


class TestFloorQuantity:
    def test_exact_multiple_passes_through(self) -> None:
        f = SymbolFilters(step_size=Decimal("0.001"))
        assert f.floor_quantity(Decimal("0.100")) == Decimal("0.100")

    def test_floors_to_step_not_rounds(self) -> None:
        f = SymbolFilters(step_size=Decimal("0.001"))
        # 0.1234 -> 0.123 (floor), not 0.124 (round)
        assert f.floor_quantity(Decimal("0.1234")) == Decimal("0.123")
        assert f.floor_quantity(Decimal("0.1239")) == Decimal("0.123")

    def test_large_step_on_meme_token(self) -> None:
        """Quantity 54151.62454... on step 1.0 -> 54151."""
        f = SymbolFilters(step_size=Decimal("1"))
        raw = Decimal("54151.62454873646209386281588")
        assert f.floor_quantity(raw) == Decimal("54151")

    def test_small_step_on_btc(self) -> None:
        f = SymbolFilters(step_size=Decimal("0.001"))
        assert f.floor_quantity(Decimal("0.01234567")) == Decimal("0.012")

    def test_zero_step_is_passthrough(self) -> None:
        """step_size=0 means 'no constraint reported'; don't mutate."""
        f = SymbolFilters(step_size=Decimal(0))
        raw = Decimal("0.123456")
        assert f.floor_quantity(raw) == raw

    def test_negative_step_is_passthrough(self) -> None:
        """Defensive: shouldn't happen but don't blow up."""
        f = SymbolFilters(step_size=Decimal("-0.001"))
        raw = Decimal("0.123")
        assert f.floor_quantity(raw) == raw

    def test_quantity_below_step_goes_to_zero(self) -> None:
        """0.0005 with step 0.001 -> 0 (caller must check min_qty)."""
        f = SymbolFilters(step_size=Decimal("0.001"))
        assert f.floor_quantity(Decimal("0.0005")) == Decimal(0)


# cap_quantity


class TestCapQuantity:
    def test_below_cap_passes_through(self) -> None:
        f = SymbolFilters(max_qty=Decimal("5000"))
        assert f.cap_quantity(Decimal("4999")) == Decimal("4999")

    def test_at_cap_passes_through(self) -> None:
        f = SymbolFilters(max_qty=Decimal("5000"))
        assert f.cap_quantity(Decimal("5000")) == Decimal("5000")

    def test_above_cap_clamps_down(self) -> None:
        f = SymbolFilters(max_qty=Decimal("5000"))
        assert f.cap_quantity(Decimal("7698")) == Decimal("5000")

    def test_zero_cap_is_passthrough(self) -> None:
        """max_qty=0 means 'no cap reported'; don't mutate."""
        f = SymbolFilters(max_qty=Decimal(0))
        assert f.cap_quantity(Decimal("7698")) == Decimal("7698")

    def test_negative_cap_is_passthrough(self) -> None:
        f = SymbolFilters(max_qty=Decimal("-1"))
        assert f.cap_quantity(Decimal("7698")) == Decimal("7698")

    def test_cap_then_floor_is_step_aligned(self) -> None:
        """floor(cap(raw)) must be <= cap and step-aligned even when the cap itself is not a step
        multiple.
        """
        f = SymbolFilters(step_size=Decimal("3"), max_qty=Decimal("5000"))
        capped = f.cap_quantity(Decimal("7698"))
        rounded = f.floor_quantity(capped)
        assert capped == Decimal("5000")
        assert rounded == Decimal("4998")  # 5000 // 3 * 3
        assert rounded <= f.max_qty


# round_price_down / round_price_up


class TestRoundPrice:
    def test_price_down_exact_multiple(self) -> None:
        f = SymbolFilters(price_tick=Decimal("0.01"))
        assert f.round_price_down(Decimal("100.00")) == Decimal("100.00")

    def test_price_down_floors(self) -> None:
        f = SymbolFilters(price_tick=Decimal("0.01"))
        assert f.round_price_down(Decimal("100.007")) == Decimal("100.00")

    def test_price_up_exact_multiple(self) -> None:
        f = SymbolFilters(price_tick=Decimal("0.01"))
        assert f.round_price_up(Decimal("100.00")) == Decimal("100.00")

    def test_price_up_ceilings(self) -> None:
        f = SymbolFilters(price_tick=Decimal("0.01"))
        assert f.round_price_up(Decimal("100.001")) == Decimal("100.01")

    def test_zero_tick_is_passthrough(self) -> None:
        f = SymbolFilters(price_tick=Decimal(0))
        assert f.round_price_down(Decimal("100.007")) == Decimal("100.007")
        assert f.round_price_up(Decimal("100.001")) == Decimal("100.001")


# quantity_passes / notional_passes


class TestQuantityPasses:
    def test_above_min_passes(self) -> None:
        f = SymbolFilters(min_qty=Decimal("0.001"))
        assert f.quantity_passes(Decimal("0.001")) is True
        assert f.quantity_passes(Decimal("0.5")) is True

    def test_below_min_fails(self) -> None:
        f = SymbolFilters(min_qty=Decimal("0.001"))
        assert f.quantity_passes(Decimal("0.0005")) is False

    def test_zero_min_admits_any_nonneg(self) -> None:
        f = SymbolFilters(min_qty=Decimal(0))
        assert f.quantity_passes(Decimal(0)) is True
        assert f.quantity_passes(Decimal("0.001")) is True


class TestNotionalPasses:
    def test_above_min_notional(self) -> None:
        f = SymbolFilters(min_notional=Decimal("5"))
        assert f.notional_passes(Decimal("0.1"), Decimal("100")) is True

    def test_below_min_notional(self) -> None:
        f = SymbolFilters(min_notional=Decimal("100"))
        assert f.notional_passes(Decimal("0.1"), Decimal("100")) is False

    def test_zero_min_notional_always_passes(self) -> None:
        f = SymbolFilters(min_notional=Decimal(0))
        assert f.notional_passes(Decimal("0.000001"), Decimal("0.01")) is True


# combine_restrictive


class TestCombineRestrictive:
    def test_takes_max_step_size(self) -> None:
        a = SymbolFilters(step_size=Decimal("0.001"))
        b = SymbolFilters(step_size=Decimal("0.01"))
        c = combine_restrictive(a, b)
        assert c.step_size == Decimal("0.01")

    def test_takes_max_min_qty(self) -> None:
        a = SymbolFilters(min_qty=Decimal("1"))
        b = SymbolFilters(min_qty=Decimal("100"))
        c = combine_restrictive(a, b)
        assert c.min_qty == Decimal("100")

    def test_zero_on_one_side_uses_other_side(self) -> None:
        """min_notional reported on only one exchange shouldn't be dropped."""
        a = SymbolFilters(min_notional=Decimal("5"))
        b = SymbolFilters(min_notional=Decimal(0))
        c = combine_restrictive(a, b)
        assert c.min_notional == Decimal("5")

    def test_takes_min_max_qty(self) -> None:
        """max_qty is an UPPER bound -> more restrictive is the SMALLER one."""
        a = SymbolFilters(max_qty=Decimal("5000"))
        b = SymbolFilters(max_qty=Decimal("10000000"))
        c = combine_restrictive(a, b)
        assert c.max_qty == Decimal("5000")
        # order-independent
        assert combine_restrictive(b, a).max_qty == Decimal("5000")

    def test_max_qty_zero_on_one_side_uses_other_side(self) -> None:
        """Cap reported on only one leg shouldn't be dropped to 'no cap'."""
        a = SymbolFilters(max_qty=Decimal("5000"))
        b = SymbolFilters(max_qty=Decimal(0))
        assert combine_restrictive(a, b).max_qty == Decimal("5000")
        assert combine_restrictive(b, a).max_qty == Decimal("5000")

    def test_max_qty_zero_on_both_stays_zero(self) -> None:
        a = SymbolFilters()
        b = SymbolFilters()
        assert combine_restrictive(a, b).max_qty == Decimal(0)

    def test_zero_on_both_stays_zero(self) -> None:
        a = SymbolFilters()
        b = SymbolFilters()
        c = combine_restrictive(a, b)
        assert c == SymbolFilters()

    def test_hedge_case_aster_strict_binance_loose(self) -> None:
        """Real-world: Binance step=1 but Aster rejected 54151.62..."""
        binance = SymbolFilters(
            min_qty=Decimal("1"),
            step_size=Decimal("1"),
            min_notional=Decimal("5"),
        )
        aster = SymbolFilters(
            min_qty=Decimal("1"),
            step_size=Decimal("1"),
            min_notional=Decimal("1"),
        )
        combined = combine_restrictive(binance, aster)
        raw = Decimal("54151.62454873646209386281588")
        rounded = combined.floor_quantity(raw)
        assert rounded == Decimal("54151")
        assert combined.quantity_passes(rounded)

    def test_combine_tradable_and(self) -> None:
        """tradable combines with and: both legs must be tradable."""
        # Both tradable -> combined tradable.
        a = SymbolFilters(tradable=True)
        b = SymbolFilters(tradable=True)
        assert combine_restrictive(a, b).tradable is True

        c = SymbolFilters(tradable=False)
        d = SymbolFilters(tradable=True)
        assert combine_restrictive(c, d).tradable is False
        assert combine_restrictive(d, c).tradable is False

        # Both non-tradable -> combined non-tradable.
        e = SymbolFilters(tradable=False)
        f = SymbolFilters(tradable=False)
        assert combine_restrictive(e, f).tradable is False


class TestTradableField:
    def test_default_is_true(self) -> None:
        # Default-constructed SymbolFilters must be tradable so that the
        # NullSymbolFiltersProvider (which returns SymbolFilters() for
        # everything) doesn't accidentally start rejecting all entries.
        assert SymbolFilters().tradable is True

    def test_explicit_false(self) -> None:
        f = SymbolFilters(
            min_qty=Decimal("1"),
            step_size=Decimal("1"),
            tradable=False,
        )
        assert f.tradable is False

    def test_tradable_does_not_affect_quantity_logic(self) -> None:
        # tradable is an independent flag -- it must not silently change how
        # floor_quantity / quantity_passes / notional_passes behave.
        f_t = SymbolFilters(min_qty=Decimal("1"), step_size=Decimal("1"), tradable=True)
        f_f = SymbolFilters(min_qty=Decimal("1"), step_size=Decimal("1"), tradable=False)
        raw = Decimal("100.7")
        assert f_t.floor_quantity(raw) == f_f.floor_quantity(raw) == Decimal("100")
        assert f_t.quantity_passes(Decimal("1")) == f_f.quantity_passes(Decimal("1")) is True


# integration-ish: realistic scenarios from the live log


class TestRealWorldScenarios:
    def test_raveusdt_would_have_worked(self) -> None:
        """The actual rejection from the live log at 12:09:41:
            quantity = 620.5719604902518487872989605
            code = -1111 Precision is over the maximum
        With step=1 (typical for low-decimal meme tokens) qty should floor to 620.
        """
        f = SymbolFilters(
            min_qty=Decimal("1"),
            step_size=Decimal("1"),
            min_notional=Decimal("5"),
        )
        raw = Decimal("620.5719604902518487872989605")
        rounded = f.floor_quantity(raw)
        assert rounded == Decimal("620")
        assert f.quantity_passes(rounded)
        assert f.notional_passes(rounded, Decimal("0.97"))

    def test_akeusdt_1500k_rounding(self) -> None:
        """AKEUSDT had qty=1502817.783... - likely step=1 for cheap tokens."""
        f = SymbolFilters(
            min_qty=Decimal("1"),
            step_size=Decimal("1"),
        )
        raw = Decimal("1502817.783343769567939887289")
        assert f.floor_quantity(raw) == Decimal("1502817")

    def test_dust_position_rejected_cleanly(self) -> None:
        f = SymbolFilters(
            min_qty=Decimal("0.001"),
            step_size=Decimal("0.001"),
        )
        raw = Decimal("0.00001")  # derived from tiny position_usd
        rounded = f.floor_quantity(raw)
        assert rounded == Decimal(0)
        assert not f.quantity_passes(rounded)
