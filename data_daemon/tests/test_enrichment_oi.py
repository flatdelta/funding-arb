"""Tests for enrichment OI fixes in liquidity sources."""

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
    CcxtDexSource,
    LighterDexSource,
)
from data_daemon.tests.conftest import lighter_row, stub_lighter_stats


_TS = datetime(2026, 4, 22, tzinfo=UTC)


# CEX _fetch_single_oi


class TestCexFetchSingleOi:
    """_fetch_single_oi: per-symbol OI for enrichment."""

    @pytest.mark.asyncio
    async def test_uses_value_when_available(self) -> None:
        """openInterestValue > 0 -> return value directly (no conversion)."""
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_open_interest = AsyncMock(
            return_value={
                "openInterestValue": 2_500_000_000.0,
                "openInterestAmount": 33000.0,
            }
        )

        result = await src._fetch_single_oi("BTC/USDT:USDT", mid_price=75000.0)

        assert result == 2_500_000_000.0

    @pytest.mark.asyncio
    async def test_malformed_oi_shapes_degrade_gracefully(self) -> None:
        # Adversarial-shape contract (hard review #8): the other tests feed exactly
        # the keys the code reads; these feed garbage.
        src = OkxCexSource()
        src._exchange = MagicMock()

        async def _oi(shape: dict) -> float:
            src._exchange.fetch_open_interest = AsyncMock(return_value=shape)
            return await src._fetch_single_oi("BTC/USDT:USDT", mid_price=70000.0)

        assert await _oi({"openInterestValue": "n/a"}) == 0.0  # non-numeric -> graceful 0
        assert await _oi({"openInterestValue": "0", "openInterestAmount": "10"}) == 700000.0  # stringy -> amount*mid
        assert await _oi({}) == 0.0  # missing keys -> 0
        assert await _oi({"openInterestValue": "1234.5"}) == 1234.5  # stringy value used directly

    @pytest.mark.asyncio
    async def test_converts_amount_when_value_zero(self) -> None:
        """Binance: openInterestValue=0 but amount=95672 -> amount x mid_price."""
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_open_interest = AsyncMock(
            return_value={
                "openInterestValue": 0,
                "openInterestAmount": 95672.0,
            }
        )

        result = await src._fetch_single_oi("BTC/USDT:USDT", mid_price=75000.0)

        assert result == pytest.approx(95672.0 * 75000.0)

    @pytest.mark.asyncio
    async def test_returns_zero_when_both_zero(self) -> None:
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_open_interest = AsyncMock(
            return_value={
                "openInterestValue": 0,
                "openInterestAmount": 0,
            }
        )

        result = await src._fetch_single_oi("BTC/USDT:USDT", mid_price=75000.0)

        assert result == 0.0

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_mid_price(self) -> None:
        """amount > 0 but mid_price = 0 -> can't convert, return 0."""
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_open_interest = AsyncMock(
            return_value={
                "openInterestValue": 0,
                "openInterestAmount": 95672.0,
            }
        )

        result = await src._fetch_single_oi("BTC/USDT:USDT", mid_price=0.0)

        assert result == 0.0

    @pytest.mark.asyncio
    async def test_api_error_returns_zero(self) -> None:
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.fetch_open_interest = AsyncMock(side_effect=ConnectionError("rate limited"))

        result = await src._fetch_single_oi("BTC/USDT:USDT", mid_price=75000.0)

        assert result == 0.0


# CEX fetch_orderbook_depth includes OI


class TestCexOrderbookDepthWithOi:
    """fetch_orderbook_depth now calls _fetch_single_oi with mid_price."""

    @pytest.mark.asyncio
    async def test_record_includes_oi(self) -> None:
        src = BinanceCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {
            "BTC/USDT:USDT": {"base": "BTC", "quote": "USDT", "swap": True, "linear": True},
        }
        src._exchange.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[75000.0, 1.0], [74999.0, 2.0]],
                "asks": [[75001.0, 1.5], [75002.0, 0.5]],
            }
        )
        src._exchange.fetch_open_interest = AsyncMock(
            return_value={
                "openInterestValue": 0,
                "openInterestAmount": 100.0,
            }
        )

        record = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert record is not None
        assert record.depth_usd > 0
        # OI = 100 BTC x mid(75000, 75001) ~ 7_500_050
        assert record.oi_usd == pytest.approx(100.0 * 75000.5, rel=0.001)

    @pytest.mark.asyncio
    async def test_oi_error_still_returns_record(self) -> None:
        """OI fetch fails -> record still has depth, oi=0."""
        src = OkxCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {
            "ETH/USDT:USDT": {"base": "ETH", "quote": "USDT", "swap": True, "linear": True},
        }
        src._exchange.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[2300.0, 10.0]],
                "asks": [[2301.0, 10.0]],
            }
        )
        src._exchange.fetch_open_interest = AsyncMock(side_effect=ConnectionError("timeout"))

        record = await src.fetch_orderbook_depth("ETHUSDT", _TS)

        assert record is not None
        assert record.depth_usd > 0
        assert record.oi_usd == 0.0


# Binance bulk OI no-op


class TestBinanceBulkOiNoOp:
    @pytest.mark.asyncio
    async def test_returns_empty_dict(self) -> None:
        """Binance _fetch_bulk_oi is a no-op - no API calls."""
        src = BinanceCexSource()
        src._exchange = MagicMock()

        result = await src._fetch_bulk_oi()

        assert result == {}
        # Should not call any exchange method
        src._exchange.fetch_open_interest.assert_not_called()


# DEX _fetch_single_oi


class TestDexFetchSingleOi:
    @pytest.mark.asyncio
    async def test_base_returns_zero(self) -> None:
        src = CcxtDexSource("generic")
        result = await src._fetch_single_oi("ETHUSDT")
        assert result == 0.0


class TestAsterFetchSingleOi:
    @pytest.mark.asyncio
    async def test_raw_http_oi(self) -> None:
        """Aster: per-symbol OI from fapi.asterdex.com."""
        src = AsterDexSource("aster")
        src._exchange = MagicMock()
        src._exchange.markets = {
            "ETH/USDT:USDT": {"base": "ETH", "quote": "USDT", "swap": True, "linear": True},
        }
        src._exchange.fetch_ticker = AsyncMock(return_value={"last": 2300.0})

        # Mock aiohttp: response with openInterest
        mock_resp = AsyncMock()
        mock_resp.json = AsyncMock(return_value={"openInterest": "83000.0", "symbol": "ETHUSDT"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await src._fetch_single_oi("ETHUSDT")

        assert result == pytest.approx(83000.0 * 2300.0)

    @pytest.mark.asyncio
    async def test_api_error_returns_zero(self) -> None:
        src = AsterDexSource("aster")

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(side_effect=ConnectionError("timeout"))
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await src._fetch_single_oi("ETHUSDT")

        assert result == 0.0

    @pytest.mark.asyncio
    async def test_zero_oi_returns_zero(self) -> None:
        src = AsterDexSource("aster")

        mock_resp = AsyncMock()
        mock_resp.json = AsyncMock(return_value={"openInterest": "0", "symbol": "ETHUSDT"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await src._fetch_single_oi("ETHUSDT")

        assert result == 0.0


# DEX fetch_orderbook_depth includes OI


class TestDexOrderbookDepthWithOi:
    @pytest.mark.asyncio
    async def test_aster_enrichment_includes_oi(self) -> None:
        """Aster fetch_orderbook_depth calls _fetch_single_oi."""
        src = AsterDexSource("aster")
        src._exchange = MagicMock()
        src._exchange.markets = {
            "ETH/USDT:USDT": {"base": "ETH", "quote": "USDT", "swap": True, "linear": True},
        }
        src._exchange.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[2300.0, 10.0]],
                "asks": [[2301.0, 10.0]],
            }
        )
        # Stub _fetch_single_oi directly
        src._fetch_single_oi = AsyncMock(return_value=190_000_000.0)

        record = await src.fetch_orderbook_depth("ETHUSDT", _TS)

        assert record is not None
        assert record.oi_usd == 190_000_000.0
        assert record.depth_usd > 0
        src._fetch_single_oi.assert_called_once_with("ETHUSDT")


# Lighter bulk: OI yes, bid/ask no


class TestLighterBulkQuotes:
    """Lighter's bulk quotes come from the socket, not from fetch_tickers()."""

    @pytest.mark.asyncio
    async def test_bulk_records_carry_oi_and_a_real_spread(self) -> None:
        src = LighterDexSource("lighter")
        src._exchange = MagicMock()
        stub_lighter_stats(
            src,
            {"ETHUSDT": lighter_row("ETH", bid="2299.0", ask="2301.0", oi="69000000")},
        )

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.symbol == "ETHUSDT"
        assert r.oi_usd == pytest.approx(69_000_000)
        assert r.best_bid == pytest.approx(2299.0)
        assert r.best_ask == pytest.approx(2301.0)
        # Before the socket, this row could only be quoted by enrichment.
        assert r.bid_ask_pct == pytest.approx(2 / 2300 * 100)


# CEX interval extraction bugfix


class TestIntervalExtractionBugfix:
    """except (ValueError, TypeError) - was Python 2 syntax."""

    def test_non_numeric_funding_interval_hours_does_not_crash(self) -> None:
        """With the bugfix, TypeError from int('abc') is properly caught."""
        src = BinanceCexSource()
        data = {
            "info": {"fundingIntervalHours": "not_a_number"},
        }
        # Should fall through to default_interval, not crash
        result = src._extract_interval(data)
        assert result == 8  # default_interval for Binance

    def test_none_funding_interval_hours_does_not_crash(self) -> None:
        src = BinanceCexSource()
        data = {
            "info": {"fundingIntervalHours": None},
        }
        result = src._extract_interval(data)
        assert result == 8
