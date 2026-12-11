"""Backtester wiring - composition root."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from pathlib import Path

from backtester.data.historical_data import HistoricalLiquidity, HistoricalPrices
from bot.application.ports.rate_repository import RateRepository
from bot.infrastructure.clock.system_clock import SystemClock
from bot.infrastructure.market_data.exchange_api_interval_provider import ExchangeApiIntervalProvider
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from shared.market_data_schema import FUNDING_RATES_DIRNAME, LIQUIDITY_DIRNAME, PRICES_HOURLY_DIRNAME


__all__ = [
    "FUNDING_RATES_DIRNAME",
    "LIQUIDITY_DIRNAME",
    "PRICES_HOURLY_DIRNAME",
    "load_backtest_data",
    "load_backtest_liquidity",
]


def load_backtest_data(
    *,
    rates_path: str | Path,
    prices_path: str | Path,
    window: tuple[datetime, datetime] | None = None,
    symbols: Collection[str] | None = None,
    exchanges: Collection[str] | None = None,
) -> tuple[RateRepository, HistoricalPrices]:
    """Wire concrete parquet-backed adapters and return them typed as ports."""
    interval_provider = ExchangeApiIntervalProvider(clock=SystemClock())
    rate_repo: RateRepository = ParquetRateRepository(
        funding_path=rates_path,
        interval_provider=interval_provider,
        window=_partition_window(window),
    )
    prices = HistoricalPrices.from_parquet(prices_path, window=window, symbols=symbols, exchanges=exchanges)
    return rate_repo, prices


def _partition_window(window: tuple[datetime, datetime] | None) -> tuple[datetime, datetime] | None:
    """Widen a run window by the engine's rate warm-up, plus a day's slack."""
    if window is None:
        return None
    from backtester.engine.simulator import RATE_WARMUP_DAYS

    start, end = window
    return start - timedelta(days=RATE_WARMUP_DAYS + 1), end


def load_backtest_liquidity(
    liquidity_path: str | Path,
    *,
    depth_basis: Iterable[str] | None = None,
    window: tuple[datetime, datetime] | None = None,
    symbols: Collection[str] | None = None,
    exchanges: Collection[str] | None = None,
) -> HistoricalLiquidity:
    return HistoricalLiquidity.from_parquet(
        liquidity_path,
        depth_basis=depth_basis,
        window=window,
        symbols=symbols,
        exchanges=exchanges,
    )
