"""The meaning of every mirror delta - pure math, one home (core module, in shared/ so the api
aggregates with the same math - the position_pnl precedent).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


def delta_fill_open_long(*, live: Decimal, sim: Decimal, qty: Decimal) -> Decimal:
    return (live - sim) * abs(qty)


def delta_fill_open_short(*, live: Decimal, sim: Decimal, qty: Decimal) -> Decimal:
    return (sim - live) * abs(qty)


def delta_fill_close_long(*, live: Decimal, sim: Decimal, qty: Decimal) -> Decimal:
    return (sim - live) * abs(qty)


def delta_fill_close_short(*, live: Decimal, sim: Decimal, qty: Decimal) -> Decimal:
    return (live - sim) * abs(qty)


def delta_funding(*, sim_accrual: Decimal, live_net: Decimal) -> Decimal:
    return sim_accrual - live_net


def delta_fees(*, sim: Decimal, live: Decimal) -> Decimal:
    return sim - live


@dataclass(frozen=True, slots=True)
class RealizedDecomposition:
    """The recon summary's row: live-vs-shadow realized gap decomposed."""

    realized_gap_usd: Decimal  # live_realized - sim_realized
    fill_open_usd: Decimal
    fill_close_usd: Decimal
    funding_usd: Decimal
    fees_usd: Decimal
    residual_usd: Decimal


def decompose_realized_gap(
    *,
    live_realized: Decimal,
    sim_realized: Decimal,
    fill_open_long: Decimal,
    fill_open_short: Decimal,
    fill_close_long: Decimal,
    fill_close_short: Decimal,
    d_funding: Decimal,
    d_fees: Decimal,
) -> RealizedDecomposition:
    """Explain live - sim realized through the measured axes."""
    fill_open = fill_open_long + fill_open_short
    fill_close = fill_close_long + fill_close_short
    explained = -(fill_open + fill_close) - d_funding + d_fees
    gap = live_realized - sim_realized
    return RealizedDecomposition(
        realized_gap_usd=gap,
        fill_open_usd=fill_open,
        fill_close_usd=fill_close,
        funding_usd=d_funding,
        fees_usd=d_fees,
        residual_usd=gap - explained,
    )
