"""Smoke coverage for NullSymbolFiltersProvider - the no-op fallback used by unit tests when use cases
need a SymbolFiltersProvider but the test doesn't care about precision rules.
"""

from __future__ import annotations

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters
from bot.infrastructure.market_data.null_symbols_filters import (
    NullSymbolFiltersProvider,
)


def test_null_provider_returns_permissive_filters() -> None:
    provider = NullSymbolFiltersProvider()
    result = provider.get(Exchange("binance"), Symbol("BTCUSDT"))
    assert result is not None  # never None - that would trigger EXCHANGE_UNAVAILABLE
    assert isinstance(result, SymbolFilters)


def test_null_provider_register_is_silently_dropped() -> None:
    provider = NullSymbolFiltersProvider()
    provider.register(Exchange("binance"), Symbol("BTCUSDT"), SymbolFilters())
    assert len(provider) == 0


def test_null_provider_unregister_returns_zero() -> None:
    provider = NullSymbolFiltersProvider()
    assert provider.unregister_exchange(Exchange("binance")) == 0


def test_null_provider_loaded_symbols_is_empty() -> None:
    provider = NullSymbolFiltersProvider()
    assert provider.loaded_symbols(Exchange("binance")) == []


def test_null_provider_len_is_zero() -> None:
    assert len(NullSymbolFiltersProvider()) == 0
