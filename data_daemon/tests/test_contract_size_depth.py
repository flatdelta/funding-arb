"""A book's sizes are in the venue's unit, and on five venues that is contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    CcxtCexSource,
    _contract_size,
)
from data_daemon.infrastructure.exchanges.ccxt_dex_source import CcxtDexSource


_TS = datetime(2025, 6, 1, tzinfo=UTC)


class TestContractSize:
    def test_it_is_read_from_the_market(self) -> None:
        exchange = SimpleNamespace(markets={"BTC/USDT:USDT": {"contractSize": 0.01}})

        assert _contract_size(exchange, "BTC/USDT:USDT") == 0.01

    @pytest.mark.parametrize(
        "market",
        [{}, {"contractSize": None}, {"contractSize": "nonsense"}, {"contractSize": 0}],
        ids=["absent", "null", "garbage", "zero"],
    )
    def test_anything_unusable_means_one_token_per_contract(self, market: dict) -> None:
        """A venue that does not say is a venue whose sizes are already tokens; guessing otherwise
        would corrupt the ones that are fine.
        """
        exchange = SimpleNamespace(markets={"BTC/USDT:USDT": market})

        assert _contract_size(exchange, "BTC/USDT:USDT") == 1.0

    def test_an_unknown_symbol_means_one(self) -> None:
        assert _contract_size(SimpleNamespace(markets={}), "BTC/USDT:USDT") == 1.0

    def test_a_venue_with_no_markets_loaded_means_one(self) -> None:
        assert _contract_size(SimpleNamespace(), "BTC/USDT:USDT") == 1.0


def _exchange(contract_size: float) -> MagicMock:
    exchange = MagicMock()
    exchange.markets = {
        "BTC/USDT:USDT": {
            "base": "BTC",
            "quote": "USDT",
            "swap": True,
            "linear": True,
            "active": True,
            "contractSize": contract_size,
        }
    }
    exchange.fetch_order_book = AsyncMock(return_value={"bids": [[100.0, 2.0]], "asks": [[101.0, 2.0]]})
    return exchange


class TestCexDepth:
    @pytest.mark.asyncio
    async def test_depth_is_notional_not_contract_count(self) -> None:
        src = CcxtCexSource()
        src._exchange = _exchange(0.01)
        src._fetch_single_oi = AsyncMock(return_value=0.0)
        src._listed_ccxt_symbol = MagicMock(return_value="BTC/USDT:USDT")

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx((100 * 2 + 101 * 2) * 0.01)

    @pytest.mark.asyncio
    async def test_a_venue_whose_contract_is_one_token_is_unchanged(self) -> None:
        src = CcxtCexSource()
        src._exchange = _exchange(1.0)
        src._fetch_single_oi = AsyncMock(return_value=0.0)
        src._listed_ccxt_symbol = MagicMock(return_value="BTC/USDT:USDT")

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)

    @pytest.mark.asyncio
    async def test_a_contract_larger_than_a_token_scales_up(self) -> None:
        """okx's DOGE contract is 1000 tokens, so omitting this understates that market as badly as it
        overstates BTC.
        """
        src = CcxtCexSource()
        src._exchange = _exchange(1000.0)
        src._fetch_single_oi = AsyncMock(return_value=0.0)
        src._listed_ccxt_symbol = MagicMock(return_value="BTC/USDT:USDT")

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx((100 * 2 + 101 * 2) * 1000)

    @pytest.mark.asyncio
    async def test_the_spread_is_untouched(self) -> None:
        """Prices are prices; only sizes carry the unit."""
        src = CcxtCexSource()
        src._exchange = _exchange(0.01)
        src._fetch_single_oi = AsyncMock(return_value=0.0)
        src._listed_ccxt_symbol = MagicMock(return_value="BTC/USDT:USDT")

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.bid_ask_pct == pytest.approx(1 / 100.5 * 100)
        assert rec.best_bid == 100.0


class TestDexDepth:
    @pytest.mark.asyncio
    async def test_depth_is_notional_not_contract_count(self) -> None:
        src = CcxtDexSource("apex")
        src._exchange = _exchange(0.001)

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx((100 * 2 + 101 * 2) * 0.001)
