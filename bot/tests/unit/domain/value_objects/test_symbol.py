"""Tests for Symbol, Exchange, ExchangePair."""

from __future__ import annotations

import pytest

from bot.domain.errors import ExchangeMismatchError, InvalidSymbolError
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)


class TestSymbol:
    def test_creation_uppercases(self):
        assert Symbol("btcusdt").value == "BTCUSDT"
        assert Symbol("  eth/usdt  ").value == "ETH/USDT"  # stripped

    def test_rejects_empty(self):
        with pytest.raises(InvalidSymbolError):
            Symbol("")
        with pytest.raises(InvalidSymbolError):
            Symbol("   ")

    def test_equality_after_normalization(self):
        assert Symbol("btcusdt") == Symbol("BTCUSDT")
        assert hash(Symbol("btcusdt")) == hash(Symbol("BTCUSDT"))

    def test_ordering(self):
        assert Symbol("ADAUSDT") < Symbol("BTCUSDT")


class TestExchange:
    def test_lowercases(self):
        assert Exchange("BINANCE").name == "binance"
        assert Exchange("  OKX  ").name == "okx"

    def test_rejects_empty(self):
        with pytest.raises(InvalidSymbolError):
            Exchange("")

    def test_equality(self):
        assert Exchange("BINANCE") == Exchange("binance")


class TestExchangePair:
    def test_valid_pair(self):
        p = ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
            dex_side=ExchangeKind.DEX,
        )
        assert p.long_exchange.name == "aster"
        assert p.short_exchange.name == "binance"
        assert p.dex_side is ExchangeKind.DEX

    def test_rejects_same_exchange_both_sides(self):
        with pytest.raises(ExchangeMismatchError):
            ExchangePair(
                long_exchange=Exchange("binance"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.CEX,
            )

    def test_case_insensitive_same_exchange(self):
        """Canonical form catches BINANCE == binance as the same exchange."""
        with pytest.raises(ExchangeMismatchError):
            ExchangePair(
                long_exchange=Exchange("BINANCE"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.CEX,
            )

    def test_dex_side_is_informational_only(self):
        """dex_side does not change comparison behavior; it's a tag."""
        a = ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
            dex_side=ExchangeKind.DEX,
        )
        b = ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
            dex_side=ExchangeKind.CEX,
        )
        # They are not equal because dex_side differs
        assert a != b
