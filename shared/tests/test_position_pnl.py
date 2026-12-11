"""basis_leg_pnl - the single-sourced per-leg mark-to-market basis PnL."""

from __future__ import annotations

from decimal import Decimal

from shared.position_pnl import basis_leg_pnl


def test_long_leg_earns_when_price_rises() -> None:
    assert basis_leg_pnl(entry=Decimal(100), current=Decimal(110), qty=Decimal(2), side="long") == Decimal(20)


def test_short_leg_earns_when_price_falls() -> None:
    # signed qty (short legs are stored negative) - magnitude is what counts.
    assert basis_leg_pnl(entry=Decimal(100), current=Decimal(95), qty=Decimal(-2), side="short") == Decimal(10)


def test_symmetric_move_nets_zero_across_legs() -> None:
    long_pnl = basis_leg_pnl(entry=Decimal(100), current=Decimal(110), qty=Decimal(1), side="long")
    short_pnl = basis_leg_pnl(entry=Decimal(100), current=Decimal(110), qty=Decimal(1), side="short")
    assert long_pnl + short_pnl == Decimal(0)


def test_float_path() -> None:
    assert basis_leg_pnl(entry=100.0, current=105.0, qty=3.0, side="long") == 15.0
