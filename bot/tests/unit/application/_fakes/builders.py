"""Builders for rate-series test fixtures."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from bot.application.dto.market_quote import MarketQuote
from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol


def rate_series_constant(
    *,
    symbol: Symbol,
    exchange: Exchange,
    hourly_rate_str: str,
    interval_hours: int = 8,
    anchor: datetime,
    n_samples: int = 42,  # 7d * (24h / 4h_step) = 42 samples
    step_hours: int = 4,
) -> RateSeries:
    """A RateSeries of constant rate, step_hours apart, ending at `anchor`."""
    hourly = Decimal(hourly_rate_str)
    raw = hourly * Decimal(interval_hours)  # so that .hourly == given
    samples = tuple(
        RateSample(
            timestamp=anchor - timedelta(hours=i * step_hours),
            rate=FundingRate(raw, interval_hours),
        )
        for i in range(n_samples)
    )
    return RateSeries.from_iterable(symbol=symbol, exchange=exchange, samples=samples)


def quote(
    *,
    symbol: Symbol,
    exchange: Exchange,
    mid_price: str,
    spread_pct: str = "0.01",
    anchor: datetime,
) -> MarketQuote:
    """A symmetric top-of-book with `spread_pct` between bid and ask."""
    mid = Decimal(mid_price)
    half = mid * Decimal(spread_pct) / Decimal(200)
    return MarketQuote(
        symbol=symbol,
        exchange=exchange,
        bid=Price(mid - half),
        ask=Price(mid + half),
        bid_quantity=Quantity(Decimal("10")),
        ask_quantity=Quantity(Decimal("10")),
        timestamp=anchor,
    )
