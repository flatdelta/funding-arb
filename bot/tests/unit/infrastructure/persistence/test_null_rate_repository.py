"""Smoke coverage for the placeholder NullRateRepository - every method returns the empty/None form."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.persistence.repositories.null_rate_repository import (
    NullRateRepository,
)


_BTC = Symbol("BTC/USDT:USDT")
_BINANCE = Exchange("binance")


@pytest.mark.asyncio
async def test_null_rate_repository_returns_empty_series() -> None:
    repo = NullRateRepository()
    series = await repo.get_series(
        symbol=_BTC,
        exchange=_BINANCE,
        until=datetime(2026, 5, 9, tzinfo=UTC),
        lookback_days=7,
    )
    assert series.samples == ()
    assert series.symbol == _BTC
    assert series.exchange == _BINANCE


@pytest.mark.asyncio
async def test_null_rate_repository_lists_are_empty() -> None:
    repo = NullRateRepository()
    assert await repo.list_symbols_for_exchange(_BINANCE) == []
    assert await repo.list_exchanges_for_symbol(_BTC) == []
