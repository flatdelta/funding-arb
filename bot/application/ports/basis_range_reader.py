"""Reads pre-entry basis range over the last 24h for one (symbol, long_exch, short_exch) triple. Used
as input to volatility-adjusted position sizing (see scripts/spike_*.py for derivation; basis_range
>= ~6% pct correlates with spike outcomes across loose-config bt training data).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


class BasisRangeReader(Protocol):
    """Compute pre-entry 24h basis range per pair from price history."""

    def basis_range_24h_pct(
        self,
        *,
        symbol: Symbol,
        long_exchange: Exchange,
        short_exchange: Exchange,
    ) -> Decimal | None:
        """Return max-min basis percent over last 24h, or None if insufficient data."""
        ...
