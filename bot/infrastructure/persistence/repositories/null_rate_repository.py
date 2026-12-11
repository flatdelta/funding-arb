"""NullRateRepository - returns empty RateSeries for every query."""

from __future__ import annotations

from datetime import datetime

from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.symbol import Exchange, Symbol


class NullRateRepository:
    """Implements RateRepository. Always returns empty data."""

    async def get_series(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        until: datetime,
        lookback_days: int,
    ) -> RateSeries:
        return RateSeries.empty(symbol=symbol, exchange=exchange)

    async def list_symbols_for_exchange(self, exchange: Exchange) -> list[Symbol]:
        return []

    async def list_exchanges_for_symbol(self, symbol: Symbol) -> list[Exchange]:
        return []
