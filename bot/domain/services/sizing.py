"""Volatility-adjusted position sizing - single source for live and backtest."""

from __future__ import annotations

from decimal import Decimal


def basis_range_size_multiplier(*, basis_range: Decimal | None, start: Decimal | None, end: Decimal | None) -> Decimal:
    """Linear sizing ramp on the pre-entry 24h basis range. Returns [0, 1]."""
    if start is None or end is None or end <= start:
        return Decimal(1)
    if basis_range is None or basis_range <= start:
        return Decimal(1)
    if basis_range >= end:
        return Decimal(0)
    return (end - basis_range) / (end - start)
