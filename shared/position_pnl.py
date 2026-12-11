"""Canonical mark-to-market basis-PnL math, shared across bounded contexts."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal


def basis_leg_pnl[N: (Decimal, float)](*, entry: N, current: N, qty: N, side: Literal["long", "short"]) -> N:
    """Mark-to-market basis PnL of one hedged leg. ``qty`` may be signed; its magnitude is used (the
    side carries the direction).
    """
    move = (current - entry) if side == "long" else (entry - current)
    return move * abs(qty)
