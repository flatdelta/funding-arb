"""mirror-deltas: the price-of-reality sign convention, pinned."""

from __future__ import annotations

from decimal import Decimal

from shared.mirror_deltas import (
    decompose_realized_gap,
    delta_fees,
    delta_fill_close_long,
    delta_fill_close_short,
    delta_fill_open_long,
    delta_fill_open_short,
    delta_funding,
)


def test_fill_deltas_per_leg() -> None:
    # Open long: live bought at 101 what sim believed costs 100 - reality worse: +2.
    assert delta_fill_open_long(live=Decimal(101), sim=Decimal(100), qty=Decimal(2)) == Decimal(2)
    # Open short: live sold at 99 what sim believed sells at 100 - worse: +2.
    assert delta_fill_open_short(live=Decimal(99), sim=Decimal(100), qty=Decimal(2)) == Decimal(2)
    # Close long: live sold the exit at 99 vs sim's 100 - worse: +2.
    assert delta_fill_close_long(live=Decimal(99), sim=Decimal(100), qty=Decimal(2)) == Decimal(2)
    # Close short: live bought back at 101 vs sim's 100 - worse: +2.
    assert delta_fill_close_short(live=Decimal(101), sim=Decimal(100), qty=Decimal(2)) == Decimal(2)
    assert delta_fill_open_long(live=Decimal(99), sim=Decimal(100), qty=Decimal(1)) == Decimal(-1)
    # Quantity arrives signed from live rows; magnitude is what scales.
    assert delta_fill_open_short(live=Decimal(99), sim=Decimal(100), qty=Decimal(-2)) == Decimal(2)


def test_funding_delta_uses_live_net_truth() -> None:
    assert delta_funding(sim_accrual=Decimal("5.5"), live_net=Decimal("4.0")) == Decimal("1.5")
    assert delta_funding(sim_accrual=Decimal("3.0"), live_net=Decimal("4.0")) == Decimal("-1.0")


def test_fees_delta_sign() -> None:
    # Positive = the model over-charges relative to reality.
    assert delta_fees(sim=Decimal("0.5"), live=Decimal("0.3")) == Decimal("0.2")


def test_summary_decomposition_adds_up() -> None:
    """Terms plus residual reproduce the realized gap exactly - the residual is named, never silenced."""
    d = decompose_realized_gap(
        live_realized=Decimal("7.00"),
        sim_realized=Decimal("10.00"),
        fill_open_long=Decimal("1.00"),
        fill_open_short=Decimal("0.50"),
        fill_close_long=Decimal("0.75"),
        fill_close_short=Decimal("0.25"),
        d_funding=Decimal("0.40"),
        d_fees=Decimal("-0.10"),
    )
    assert d.realized_gap_usd == Decimal("-3.00")
    explained = -(d.fill_open_usd + d.fill_close_usd) - d.funding_usd + d.fees_usd
    assert explained + d.residual_usd == d.realized_gap_usd


def test_decomposition_residual_is_zero_when_axes_explain_everything() -> None:
    """A synthetic round trip where the only differences are the measured axes: the residual must be
    exactly zero.
    """
    qty = Decimal(1)
    d = decompose_realized_gap(
        live_realized=Decimal(16),
        sim_realized=Decimal(20),
        fill_open_long=(Decimal(100) - Decimal(99)) * qty,
        fill_open_short=(Decimal(101) - Decimal(100)) * qty,
        fill_close_long=(Decimal(111) - Decimal(110)) * qty,
        fill_close_short=(Decimal(95) - Decimal(94)) * qty,
        d_funding=Decimal(3) - Decimal(2),
        d_fees=Decimal(2) - Decimal(1),
    )
    assert d.residual_usd == Decimal(0)
    assert d.realized_gap_usd == Decimal(-4)
