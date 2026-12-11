"""Produces `RateSeries` on demand for (symbol, exchange) pairs. Infrastructure
implementations are responsible for:
    1. Loading raw rate records from whatever source (CSV, DB, API)
    2. Performing all interval normalization before constructing FundingRate
    3. Caching as appropriate
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.symbol import Exchange, Symbol


class RateRepository(Protocol):
    async def get_series(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        until: datetime,
        lookback_days: int,
    ) -> RateSeries:
        """Return a RateSeries containing all samples in `[until - lookback_days * 24h, until]`,
        inclusive. Returns an empty RateSeries if no samples are available - never None.
        """
        ...

    async def list_symbols_for_exchange(self, exchange: Exchange) -> list[Symbol]:
        """All symbols the exchange has any rate history for."""
        ...

    async def list_exchanges_for_symbol(self, symbol: Symbol) -> list[Exchange]:
        """All exchanges that have any rate history for `symbol`."""
        ...
