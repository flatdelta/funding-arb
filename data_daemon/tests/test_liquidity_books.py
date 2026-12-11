"""Tests for fetch_liquidity() hook-based implementation."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    BinanceCexSource,
    OkxCexSource,
)
from data_daemon.infrastructure.exchanges.ccxt_dex_source import (
    AsterDexSource,
    LighterDexSource,
    _parse_ob_levels,
)
from data_daemon.tests.conftest import lighter_row, stub_lighter_stats


_TS = datetime(2026, 4, 21, tzinfo=UTC)


# Orderbook parsing


class TestParseObLevels:
    def test_2_tuple(self) -> None:
        raw = [[100.0, 1.5], [99.0, 2.0]]
        assert _parse_ob_levels(raw) == [(100.0, 1.5), (99.0, 2.0)]

    def test_3_tuple_okx(self) -> None:
        """OKX returns [price, qty, num_orders]."""
        raw = [[75815.3, 229.69, 0], [75815.2, 100.0, 5]]
        assert _parse_ob_levels(raw) == [(75815.3, 229.69), (75815.2, 100.0)]

    def test_empty(self) -> None:
        assert _parse_ob_levels([]) == []

    def test_short_level_skipped(self) -> None:
        raw = [[100.0], [99.0, 2.0]]
        assert _parse_ob_levels(raw) == [(99.0, 2.0)]


# CEX Base class


class TestCexBaseFetchLiquidity:
    @pytest.mark.asyncio
    async def test_merges_bid_ask_and_oi(self) -> None:
        """Base fetch_liquidity merges results from both hooks."""
        src = BinanceCexSource()
        src._fetch_bulk_bid_ask = AsyncMock(
            return_value={
                "BTCUSDT": (75000.0, 75001.0),
                "ETHUSDT": (2300.0, 2301.0),
            }
        )
        src._fetch_bulk_oi = AsyncMock(
            return_value={
                "BTCUSDT": 5_000_000_000.0,
                "SOLUSDT": 500_000.0,
            }
        )

        records = await src.fetch_liquidity(_TS)

        syms = {r.symbol for r in records}
        assert "BTCUSDT" in syms
        assert "ETHUSDT" in syms
        assert "SOLUSDT" in syms

        btc = next(r for r in records if r.symbol == "BTCUSDT")
        assert btc.best_bid == 75000.0
        assert btc.best_ask == 75001.0
        assert btc.oi_usd == 5_000_000_000.0
        assert btc.bid_ask_pct > 0

        # SOLUSDT has OI but no bid/ask
        sol = next(r for r in records if r.symbol == "SOLUSDT")
        assert sol.best_bid == 0.0
        assert sol.oi_usd == 500_000.0

    @pytest.mark.asyncio
    async def test_empty_hooks(self) -> None:
        src = OkxCexSource()
        src._fetch_bulk_bid_ask = AsyncMock(return_value={})
        src._fetch_bulk_oi = AsyncMock(return_value={})

        records = await src.fetch_liquidity(_TS)
        assert records == []


# Binance


class TestBinanceBulkBidAsk:
    @pytest.mark.asyncio
    async def test_parses_fetch_bids_asks(self) -> None:
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_bids_asks = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {"bid": 75000.0, "ask": 75001.0},
                "ETH/USDT:USDT": {"bid": 2300.0, "ask": 2301.0},
                "BTC/USD:USD": {"bid": 75000.0, "ask": 75001.0},  # inverse, skip
            }
        )

        result = await src._fetch_bulk_bid_ask()

        assert "BTCUSDT" in result
        assert "ETHUSDT" in result
        assert result["BTCUSDT"] == (75000.0, 75001.0)
        # Inverse contract should be skipped
        assert len(result) == 2


# OKX


class TestOkxBulkOi:
    @pytest.mark.asyncio
    async def test_parses_public_open_interest(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.publicGetPublicOpenInterest = AsyncMock(
            return_value={
                "data": [
                    {"instId": "BTC-USDT-SWAP", "oi": "100", "oiUsd": "7500000"},
                    {"instId": "ETH-USDT-SWAP", "oi": "1000", "oiUsd": "2300000"},
                    {"instId": "BTC-USD-SWAP", "oi": "50", "oiUsd": "3750000"},  # no USDT
                ],
            }
        )

        result = await src._fetch_bulk_oi()

        assert result["BTCUSDT"] == 7_500_000.0
        assert result["ETHUSDT"] == 2_300_000.0
        assert "BTCUSD" not in result  # USD-margined skipped

    @pytest.mark.asyncio
    async def test_bid_ask_from_tickers(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_tickers = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {"bid": 75000.0, "ask": 75001.0},
            }
        )

        result = await src._fetch_bulk_bid_ask()

        assert result["BTCUSDT"] == (75000.0, 75001.0)


# Lighter


class TestLighterBulkOi:
    @pytest.mark.asyncio
    async def test_oi_from_the_socket_is_already_usd(self) -> None:
        src = LighterDexSource("lighter")
        src._exchange = MagicMock()
        stub_lighter_stats(
            src,
            {
                "ETHUSDT": lighter_row("ETH", oi="73600000"),
                "BTCUSDT": lighter_row("BTC", oi="7500000"),
            },
        )

        result = await src._fetch_bulk_oi()

        assert result["ETHUSDT"] == pytest.approx(73_600_000)
        assert result["BTCUSDT"] == pytest.approx(7_500_000)

    @pytest.mark.asyncio
    async def test_zero_oi_skipped(self) -> None:
        src = LighterDexSource("lighter")
        src._exchange = MagicMock()
        src._exchange.fetch_tickers = AsyncMock(return_value={})
        stub_lighter_stats(src, {"ETHUSDT": lighter_row("ETH", oi="0")})

        result = await src._fetch_bulk_oi()
        assert result == {}


# Aster


class TestAsterBulkBidAsk:
    @pytest.mark.asyncio
    async def test_raw_http_book_ticker(self) -> None:
        src = AsterDexSource("aster")

        mock_response = AsyncMock()
        mock_response.json = AsyncMock(
            return_value=[
                {"symbol": "BTCUSDT", "bidPrice": "75000.0", "askPrice": "75001.0"},
                {"symbol": "ETHUSDT", "bidPrice": "2300.0", "askPrice": "2301.0"},
                {"symbol": "ETHUSD", "bidPrice": "2300.0", "askPrice": "2301.0"},
            ]
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await src._fetch_bulk_bid_ask()

        assert result["BTCUSDT"] == (75000.0, 75001.0)
        assert result["ETHUSDT"] == (2300.0, 2301.0)
        assert "ETHUSD" not in result  # non-USDT skipped


# fetch_orderbook_depth with 3-tuple


class TestFetchOrderbookDepth:
    @pytest.mark.asyncio
    async def test_handles_3_tuple_okx(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {"BTC/USDT:USDT": {"base": "BTC", "quote": "USDT", "swap": True, "linear": True}}
        src._exchange.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[75000.0, 1.0, 5], [74999.0, 2.0, 3]],
                "asks": [[75001.0, 1.5, 4], [75002.0, 0.5, 2]],
            }
        )

        record = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert record is not None
        assert record.best_bid == 75000.0
        assert record.best_ask == 75001.0
        assert record.depth_usd > 0

    @pytest.mark.asyncio
    async def test_handles_2_tuple_binance(self) -> None:
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {"BTC/USDT:USDT": {"base": "BTC", "quote": "USDT", "swap": True, "linear": True}}
        src._exchange.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[75000.0, 1.0], [74999.0, 2.0]],
                "asks": [[75001.0, 1.5], [75002.0, 0.5]],
            }
        )

        record = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert record is not None
        assert record.best_bid == 75000.0


# fetch_orderbook_depth: unlisted-symbol skip (generic-noise fix)


class TestOrderbookUnlistedSymbolSkip:
    @pytest.mark.asyncio
    async def test_unlisted_symbol_returns_none_without_probe(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {"BTC/USDT:USDT": {"base": "BTC", "quote": "USDT", "swap": True, "linear": True}}
        src._exchange.fetch_order_book = AsyncMock(side_effect=AssertionError("must not be called"))

        record = await src.fetch_orderbook_depth("GRASSUSDT", _TS)

        assert record is None
        src._exchange.fetch_order_book.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_markets_stays_permissive(self) -> None:
        """Markets not loaded yet -> keep the old probe-and-see behaviour."""
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {}
        src._exchange.fetch_order_book = AsyncMock(return_value={"bids": [[1.0, 1.0]], "asks": [[1.1, 1.0]]})
        src._exchange.fetch_open_interest = AsyncMock(side_effect=Exception("not supported"))

        record = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert record is not None
        src._exchange.fetch_order_book.assert_called_once()

    @pytest.mark.asyncio
    async def test_unmapped_base_fallback_when_mapping_misses(self) -> None:
        """Venue-coin mapping is a heuristic: when the mapped market (e.g. binance 1000TURBO) doesn't
        exist but the plain one does, the plain market must be used instead of raising BadSymbol.
        """
        src = BinanceCexSource()
        src._exchange = MagicMock()
        # Only the PLAIN market exists; the venue-mapping candidate doesn't.
        src._exchange.markets = {"TURBO/USDT:USDT": {"base": "TURBO", "quote": "USDT", "swap": True, "linear": True}}

        mapped = src._to_exchange_coin("TURBO")
        resolved = src._to_ccxt_symbol("TURBOUSDT")

        if mapped != "TURBO":
            assert resolved == "TURBO/USDT:USDT"
        else:  # mapping is identity on this ccxt version - still resolves plain
            assert resolved == "TURBO/USDT:USDT"

    @pytest.mark.asyncio
    async def test_listed_but_inactive_symbol_skipped(self) -> None:
        """bingx IP-USDT class: contract still in markets but suspended (active=False) - venue rejects
        every probe with offline/pause codes.
        """
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {
            "IP/USDT:USDT": {"base": "IP", "quote": "USDT", "swap": True, "linear": True, "active": False}
        }
        src._exchange.fetch_order_book = AsyncMock(side_effect=AssertionError("must not be called"))

        record = await src.fetch_orderbook_depth("IPUSDT", _TS)

        assert record is None
        src._exchange.fetch_order_book.assert_not_called()


class TestBulkTickerIsReadOnce:
    """Prices, bid/ask and open interest all derive from one payload."""

    @pytest.mark.asyncio
    async def test_two_consumers_share_a_single_read(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_tickers = AsyncMock(
            return_value={"BTC/USDT:USDT": {"bid": 75000.0, "ask": 75001.0, "last": 75000.5, "info": {}}}
        )

        await src._fetch_bulk_bid_ask()
        await src._fetch_bulk_oi()

        assert src._exchange.fetch_tickers.await_count == 1

    @pytest.mark.asyncio
    async def test_a_later_cycle_reads_again(self, monkeypatch) -> None:
        import data_daemon.infrastructure.exchanges.ccxt_cex_source as mod

        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_tickers = AsyncMock(return_value={})

        await src._fetch_bulk_bid_ask()
        src._tickers_at -= mod._TICKERS_TTL_SEC + 1
        await src._fetch_bulk_bid_ask()

        assert src._exchange.fetch_tickers.await_count == 2

    @pytest.mark.asyncio
    async def test_the_cached_payload_is_the_one_returned(self) -> None:
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_tickers = AsyncMock(return_value={"BTC/USDT:USDT": {"bid": 75000.0, "ask": 75001.0}})

        first = await src._fetch_bulk_bid_ask()
        second = await src._fetch_bulk_bid_ask()

        assert first == second == {"BTCUSDT": (75000.0, 75001.0)}
