"""Tests for CcxtCexSource bulk-market filter and dedup."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    BackpackCexSource,
    BinanceCexSource,
    BingxCexSource,
    GateCexSource,
    HtxCexSource,
    KucoinCexSource,
    MexcCexSource,
    OkxCexSource,
    PhemexCexSource,
)


# Helpers


def _stub_exchange(
    *,
    markets: dict[str, dict[str, Any]] | None = None,
    tickers: dict[str, dict[str, Any]] | None = None,
    bids_asks: dict[str, dict[str, Any]] | None = None,
    funding_rates: dict[str, dict[str, Any]] | None = None,
) -> MagicMock:
    ex = MagicMock()
    ex.markets = markets or {}
    ex.load_markets = AsyncMock(return_value=ex.markets)
    ex.fetch_tickers = AsyncMock(return_value=tickers or {})
    ex.fetch_bids_asks = AsyncMock(return_value=bids_asks or {})
    ex.fetch_funding_rates = AsyncMock(return_value=funding_rates or {})
    return ex


def _eth_perp_market() -> dict[str, Any]:
    return {"linear": True, "inverse": False, "settle": "USDT", "expiry": None}


def _eth_quarterly_market(expiry: int = 1814400000) -> dict[str, Any]:
    return {"linear": True, "inverse": False, "settle": "USDT", "expiry": expiry}


def _eth_inverse_market() -> dict[str, Any]:
    return {"linear": False, "inverse": True, "settle": "ETH", "expiry": None}


def _eth_usdc_market() -> dict[str, Any]:
    return {"linear": True, "inverse": False, "settle": "USDC", "expiry": None}


def _eth_spot_market() -> dict[str, Any]:
    return {"linear": False, "inverse": False, "settle": None, "expiry": None}


# _is_target_market: positive cases


class TestIsTargetMarketPositive:
    def test_usdt_linear_perp_passes(self) -> None:
        src = BinanceCexSource()
        src._exchange = _stub_exchange(markets={"ETH/USDT:USDT": _eth_perp_market()})
        assert src._is_target_market("ETH/USDT:USDT") is True

    def test_btc_perp_passes(self) -> None:
        src = BinanceCexSource()
        src._exchange = _stub_exchange(markets={"BTC/USDT:USDT": _eth_perp_market()})
        assert src._is_target_market("BTC/USDT:USDT") is True


# _is_target_market: negative cases


class TestIsTargetMarketRejects:
    def test_quarterly_future_rejected(self) -> None:
        src = BinanceCexSource()
        sym = "ETH/USDT:USDT-260626"
        src._exchange = _stub_exchange(markets={sym: _eth_quarterly_market()})
        assert src._is_target_market(sym) is False

    def test_inverse_contract_rejected(self) -> None:
        src = BinanceCexSource()
        sym = "ETH/USD:ETH"
        src._exchange = _stub_exchange(markets={sym: _eth_inverse_market()})
        assert src._is_target_market(sym) is False

    def test_usdc_settled_rejected(self) -> None:
        """USDC-settled perps would collapse to ETHUSDT under _normalise_symbol."""
        src = BinanceCexSource()
        sym = "ETH/USDC:USDC"
        src._exchange = _stub_exchange(markets={sym: _eth_usdc_market()})
        assert src._is_target_market(sym) is False

    def test_spot_rejected(self) -> None:
        src = BinanceCexSource()
        sym = "ETH/USDT"
        src._exchange = _stub_exchange(markets={sym: _eth_spot_market()})
        assert src._is_target_market(sym) is False


# _is_target_market: fallback when markets metadata unavailable


class TestIsTargetMarketFallback:
    """Without markets metadata, fall back to canonical CCXT format string."""

    def test_canonical_perp_format_passes(self) -> None:
        src = BinanceCexSource()
        src._exchange = _stub_exchange()  # markets={}
        assert src._is_target_market("BTC/USDT:USDT") is True

    def test_quarterly_suffix_rejected_in_fallback(self) -> None:
        src = BinanceCexSource()
        src._exchange = _stub_exchange()
        assert src._is_target_market("ETH/USDT:USDT-260626") is False

    def test_spot_string_rejected_in_fallback(self) -> None:
        src = BinanceCexSource()
        src._exchange = _stub_exchange()
        assert src._is_target_market("ETH/USDT") is False

    def test_no_exchange_falls_back_to_string(self) -> None:
        """Defensive: even before the exchange is wired, helper shouldn't crash."""
        src = BinanceCexSource()
        # _exchange remains None
        assert src._is_target_market("BTC/USDT:USDT") is True
        assert src._is_target_market("ETH/USDT:USDT-260626") is False


# fetch_prices: dedup + filter integration


@pytest.mark.asyncio
class TestFetchPricesFiltersAndDedups:
    async def test_keeps_perp_drops_quarterly_and_inverse(self) -> None:
        """The bug we hit: 5 ETHUSDT rows per tick with 5 different prices."""
        src = BinanceCexSource()
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),
            "ETH/USDT:USDT-260925": _eth_quarterly_market(expiry=1822200000),
            "ETH/USD:ETH": _eth_inverse_market(),
            "ETH/USDC:USDC": _eth_usdc_market(),
        }
        tickers = {
            "ETH/USDT:USDT": {"last": 2400.0},
            "ETH/USDT:USDT-260626": {"last": 2417.0},
            "ETH/USDT:USDT-260925": {"last": 2419.0},
            "ETH/USD:ETH": {"last": 0.0306},  # inverse contract
            "ETH/USDC:USDC": {"last": 2398.0},
        }
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))

        assert len(records) == 1, f"expected 1 row, got {len(records)}: {records}"
        assert records[0].symbol == "ETHUSDT"
        assert records[0].price == 2400.0  # the perp, not contango/inverse
        assert records[0].exchange == "binance"

    async def test_dedup_when_two_targets_normalise_same(self) -> None:
        """Defense in depth: even if filter slips, dedup keeps single row."""
        src = BinanceCexSource()
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            # Both pass _is_target_market because metadata says they're perps,
            # but they normalise to the same symbol.
            "ETH/USDT": _eth_perp_market(),  # would normalise to ETHUSDT too
        }
        tickers = {
            "ETH/USDT:USDT": {"last": 2400.0},
            "ETH/USDT": {"last": 2399.5},
        }
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))

        assert len(records) == 1
        # First-write-wins; iteration order = dict order = insertion order
        assert records[0].price == 2400.0

    async def test_multiple_distinct_symbols_all_kept(self) -> None:
        src = BinanceCexSource()
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT": _eth_perp_market(),
            "SOL/USDT:USDT": _eth_perp_market(),
        }
        tickers = {
            "BTC/USDT:USDT": {"last": 65000.0},
            "ETH/USDT:USDT": {"last": 2400.0},
            "SOL/USDT:USDT": {"last": 90.0},
        }
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))

        assert len(records) == 3
        assert {r.symbol for r in records} == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}

    async def test_skips_ticker_with_zero_price(self) -> None:
        """Pre-existing behaviour preserved: last<=0 with no book dropped."""
        src = BinanceCexSource()
        src._exchange = _stub_exchange(
            markets={"ETH/USDT:USDT": _eth_perp_market()},
            tickers={"ETH/USDT:USDT": {"last": 0}},
        )
        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))
        assert records == []

    async def test_last_zero_with_live_book_uses_bid_ask_mid(self) -> None:
        """MEXC (and thin/new perps) report ``last = 0`` - not None - for a contract with no recent
        trade while the book is live.
        """
        src = BinanceCexSource()
        src._exchange = _stub_exchange(
            markets={"ANSEM/USDT:USDT": _eth_perp_market()},
            tickers={"ANSEM/USDT:USDT": {"last": 0, "bid": 0.30, "ask": 0.32}},
        )
        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))
        assert len(records) == 1
        assert records[0].symbol == "ANSEMUSDT"
        assert records[0].price == pytest.approx(0.31)  # (0.30 + 0.32) / 2

    async def test_last_none_with_live_book_uses_bid_ask_mid(self) -> None:
        """last=None also falls back to the mid (pre-existing, pinned)."""
        src = BinanceCexSource()
        src._exchange = _stub_exchange(
            markets={"ETH/USDT:USDT": _eth_perp_market()},
            tickers={"ETH/USDT:USDT": {"last": None, "bid": 2399.0, "ask": 2401.0}},
        )
        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))
        assert len(records) == 1
        assert records[0].price == pytest.approx(2400.0)

    async def test_last_zero_no_book_still_dropped(self) -> None:
        """last=0 and no valid bid/ask -> genuinely no price -> dropped."""
        src = BinanceCexSource()
        src._exchange = _stub_exchange(
            markets={"ETH/USDT:USDT": _eth_perp_market()},
            tickers={"ETH/USDT:USDT": {"last": 0, "bid": 0, "ask": 0}},
        )
        records = await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))
        assert records == []


# fetch_prices: markets reload (mid-run listings)


@pytest.mark.asyncio
class TestFetchPricesReloadsMarkets:
    """A perp listed after connect must show up in the price path."""

    async def test_new_listing_picked_up_after_reload(self) -> None:
        src = BinanceCexSource()
        ex = _stub_exchange(
            markets={"ETH/USDT:USDT": _eth_perp_market()},
            tickers={
                "ETH/USDT:USDT": {"last": 2400.0},
                "CASHCAT/USDT:USDT": {"last": 0.198},
            },
        )

        # Real ccxt: load_markets(reload=True) refreshes the cache in place,
        # after which the new listing's ticker maps to its unified symbol.
        async def _reload(reload: bool = False) -> dict[str, Any]:
            ex.markets["CASHCAT/USDT:USDT"] = _eth_perp_market()
            return ex.markets

        ex.load_markets = AsyncMock(side_effect=_reload)
        src._exchange = ex

        records = await src.fetch_prices(datetime(2026, 7, 11, tzinfo=UTC))

        ex.load_markets.assert_awaited_once_with(reload=True)
        assert {r.symbol for r in records} == {"ETHUSDT", "CASHCATUSDT"}

    async def test_reload_failure_keeps_stale_snapshot(self) -> None:
        """A transient reload error must not drop the whole price tick."""
        src = BinanceCexSource()
        ex = _stub_exchange(
            markets={"ETH/USDT:USDT": _eth_perp_market()},
            tickers={"ETH/USDT:USDT": {"last": 2400.0}},
        )
        ex.load_markets = AsyncMock(side_effect=Exception("boom"))
        src._exchange = ex

        records = await src.fetch_prices(datetime(2026, 7, 11, tzinfo=UTC))

        assert len(records) == 1
        assert records[0].symbol == "ETHUSDT"


# fetch_funding_rates: same filter + dedup


@pytest.mark.asyncio
class TestFetchFundingRatesFiltersAndDedups:
    async def test_quarterly_futures_excluded(self) -> None:
        src = BinanceCexSource()
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),
        }
        funding = {
            "ETH/USDT:USDT": {"fundingRate": 0.0001, "interval": "8h"},
            "ETH/USDT:USDT-260626": {"fundingRate": 0.0005, "interval": "8h"},
        }
        src._exchange = _stub_exchange(markets=markets, funding_rates=funding)

        records = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))

        assert len(records) == 1
        assert records[0].symbol == "ETHUSDT"
        assert records[0].rate == 0.0001  # perp, not quarterly


# KuCoin: funding from /contracts/active (no bulk fetch_funding_rates)


def _ku_contract(symbol: str, rate: float, granularity_ms: int = 28_800_000) -> dict[str, Any]:
    """A kucoinfutures fetch_markets() entry: funding lives in info."""
    return {
        "symbol": symbol,
        "info": {"fundingFeeRate": rate, "fundingRateGranularity": granularity_ms},
    }


@pytest.mark.asyncio
class TestKucoinFundingFromContracts:
    """KuCoin Futures lacks CCXT bulk fetch_funding_rates; the source reads fundingFeeRate +
    fundingRateGranularity off fetch_markets() instead.
    """

    def _src_with(self, contracts: list[dict[str, Any]], markets: dict[str, Any]) -> KucoinCexSource:
        src = KucoinCexSource()
        ex = MagicMock()
        ex.markets = markets
        ex.fetch_markets = AsyncMock(return_value=contracts)
        src._exchange = ex
        return src

    async def test_parses_rate_and_per_symbol_interval(self) -> None:
        # BTC at 8h, ETH at 4h - interval must come from granularity per symbol,
        # not a flat default, or rate_8h is mis-scaled.
        contracts = [
            _ku_contract("BTC/USDT:USDT", 0.0001, granularity_ms=28_800_000),
            _ku_contract("ETH/USDT:USDT", 0.0002, granularity_ms=14_400_000),
        ]
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT": _eth_perp_market(),
        }
        src = self._src_with(contracts, markets)

        records = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))

        by = {r.symbol: r for r in records}
        assert by["BTCUSDT"].interval_hours == 8
        assert by["BTCUSDT"].rate == 0.0001
        assert by["BTCUSDT"].rate_8h == pytest.approx(0.0001)  # 8h: no scaling
        assert by["ETHUSDT"].interval_hours == 4
        assert by["ETHUSDT"].rate_8h == pytest.approx(0.0002 * (8 / 4))  # 4h -> 2x
        assert by["BTCUSDT"].exchange == "kucoin"

    async def test_skips_contract_without_funding_rate(self) -> None:
        contracts = [
            _ku_contract("BTC/USDT:USDT", 0.0001),
            {
                "symbol": "ETH/USDT:USDT",
                "info": {"fundingRateGranularity": 28_800_000},
            },  # no rate
        ]
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT": _eth_perp_market(),
        }
        src = self._src_with(contracts, markets)

        records = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))

        assert {r.symbol for r in records} == {"BTCUSDT"}

    async def test_filters_non_perp_and_dedups(self) -> None:
        contracts = [
            _ku_contract("ETH/USDT:USDT", 0.0001),
            _ku_contract("ETH/USDT:USDT-260626", 0.0009),  # quarterly
            _ku_contract("ETH/USD:ETH", 0.0007),  # inverse
        ]
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),
            "ETH/USD:ETH": _eth_inverse_market(),
        }
        src = self._src_with(contracts, markets)

        records = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))

        assert len(records) == 1
        assert records[0].symbol == "ETHUSDT"
        assert records[0].rate == 0.0001  # perp only

    async def test_missing_granularity_falls_back_to_default(self) -> None:
        contracts = [{"symbol": "BTC/USDT:USDT", "info": {"fundingFeeRate": 0.0003}}]
        markets = {"BTC/USDT:USDT": _eth_perp_market()}
        src = self._src_with(contracts, markets)

        records = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))

        assert records[0].interval_hours == 8  # default_interval
        assert records[0].rate_8h == pytest.approx(0.0003)


@pytest.mark.asyncio
class TestKucoinLiquidityHooks:
    """KuCoin liquidity is wired off calls we already make: bid/ask from fetch_tickers (GET
    /allTickers), OI from the /contracts/active payload.
    """

    def _src(self, *, markets: dict[str, Any], contracts=None, all_tickers=None) -> KucoinCexSource:
        src = KucoinCexSource()
        ex = MagicMock()
        ex.markets = markets
        ex.fetch_markets = AsyncMock(return_value=contracts or [])
        ex.futuresPublicGetAllTickers = AsyncMock(return_value={"data": all_tickers or []})
        src._exchange = ex
        return src

    async def test_bulk_oi_converts_lots_via_multiplier(self) -> None:
        contracts = [
            {
                "symbol": "BTC/USDT:USDT",
                "info": {
                    "openInterest": "4955514",
                    "multiplier": "0.001",
                    "markPrice": "89131.36",
                },
            }
        ]
        markets = {"BTC/USDT:USDT": _eth_perp_market()}
        src = self._src(markets=markets, contracts=contracts)

        oi = await src._fetch_bulk_oi()

        assert oi["BTCUSDT"] == pytest.approx(4_955_514 * 0.001 * 89_131.36)

    async def test_bulk_oi_skips_missing_or_zero_and_non_perp(self) -> None:
        contracts = [
            {
                "symbol": "ETH/USDT:USDT",
                "info": {
                    "openInterest": "1000",
                    "multiplier": "0.01",
                    "markPrice": "2400",
                },
            },
            {
                "symbol": "ETH/USDT:USDT-260626",
                "info": {
                    "openInterest": "9",
                    "multiplier": "0.01",
                    "markPrice": "2417",
                },
            },
            {
                "symbol": "AAA/USDT:USDT",
                "info": {"multiplier": "1", "markPrice": "1"},
            },  # no OI
            {
                "symbol": "BBB/USDT:USDT",
                "info": {"openInterest": "0", "multiplier": "1", "markPrice": "1"},
            },  # zero
        ]
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),
            "AAA/USDT:USDT": _eth_perp_market(),
            "BBB/USDT:USDT": _eth_perp_market(),
        }
        src = self._src(markets=markets, contracts=contracts)

        oi = await src._fetch_bulk_oi()

        assert set(oi) == {"ETHUSDT"}
        assert oi["ETHUSDT"] == pytest.approx(1000 * 0.01 * 2400)

    async def test_bulk_bid_ask_from_alltickers_maps_native_id(self) -> None:
        # /allTickers reports native ids (XBTUSDTM); map to BASEUSDT via market id.
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "id": "XBTUSDTM"},
            "ETH/USDT:USDT-260626": {**_eth_quarterly_market(), "id": "ETHUSDTM260626"},
        }
        all_tickers = [
            {
                "symbol": "XBTUSDTM",
                "bestBidPrice": "89130.0",
                "bestAskPrice": "89132.0",
            },
            {
                "symbol": "ETHUSDTM260626",
                "bestBidPrice": "2416.0",
                "bestAskPrice": "2418.0",
            },  # quarterly
            {
                "symbol": "UNKNOWNUSDTM",
                "bestBidPrice": "1.0",
                "bestAskPrice": "1.1",
            },  # not in markets
        ]
        src = self._src(markets=markets, all_tickers=all_tickers)

        ba = await src._fetch_bulk_bid_ask()

        assert ba == {"BTCUSDT": (89130.0, 89132.0)}

    async def test_bulk_bid_ask_skips_zero_or_missing(self) -> None:
        markets = {"BTC/USDT:USDT": {**_eth_perp_market(), "id": "XBTUSDTM"}}
        all_tickers = [{"symbol": "XBTUSDTM", "bestBidPrice": "0", "bestAskPrice": "89132.0"}]
        src = self._src(markets=markets, all_tickers=all_tickers)

        assert await src._fetch_bulk_bid_ask() == {}

    async def test_orderbook_depth_limit_is_100_for_kucoin(self) -> None:
        # KuCoin rejects fetch_order_book(limit=50) - must use 20 or 100.
        from data_daemon.infrastructure.exchanges.ccxt_cex_source import CcxtCexSource

        assert CcxtCexSource.orderbook_depth_limit == 50  # base default
        assert KucoinCexSource.orderbook_depth_limit == 100

        markets = {"BTC/USDT:USDT": {**_eth_perp_market(), "id": "XBTUSDTM"}}
        src = self._src(markets=markets)
        ob = {"bids": [[89130.0, 2.0]], "asks": [[89132.0, 3.0]]}
        src._exchange.fetch_order_book = AsyncMock(return_value=ob)
        src._exchange.fetch_open_interest = AsyncMock(side_effect=Exception("not supported"))

        await src.fetch_orderbook_depth("BTCUSDT", datetime(2026, 4, 27, tzinfo=UTC))

        # the limit kwarg passed through must be KuCoin's 100, not the base 50
        _, kwargs = src._exchange.fetch_order_book.call_args
        assert kwargs.get("limit") == 100


@pytest.mark.asyncio
class TestBulkBidAskFiltersAndDedups:
    async def test_binance_filters_dated_futures(self) -> None:
        src = BinanceCexSource()
        markets = {
            "ETH/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),
        }
        bids_asks = {
            "ETH/USDT:USDT": {"bid": 2399.5, "ask": 2400.5},
            "ETH/USDT:USDT-260626": {"bid": 2416.0, "ask": 2418.0},
        }
        src._exchange = _stub_exchange(markets=markets, bids_asks=bids_asks)

        result = await src._fetch_bulk_bid_ask()

        assert "ETHUSDT" in result
        assert result["ETHUSDT"] == (2399.5, 2400.5)
        assert len(result) == 1

    async def test_okx_filters_inverse_contracts(self) -> None:
        src = OkxCexSource()
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "BTC/USD:BTC": _eth_inverse_market(),
        }
        tickers = {
            "BTC/USDT:USDT": {"bid": 64999.0, "ask": 65001.0},
            "BTC/USD:BTC": {"bid": 0.0000153, "ask": 0.0000154},  # inverse-format
        }
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        result = await src._fetch_bulk_bid_ask()

        assert "BTCUSDT" in result
        assert result["BTCUSDT"] == (64999.0, 65001.0)
        assert len(result) == 1


# Gate / BingX / HTX: shared ticker bid/ask + per-venue OI


@pytest.mark.asyncio
@pytest.mark.parametrize("src_cls", [GateCexSource, BingxCexSource, HtxCexSource])
class TestTickerBidAskVenues:
    """Gate/BingX/HTX all delegate _fetch_bulk_bid_ask to the shared _bulk_bid_ask_from_tickers helper."""

    def _src(self, src_cls, markets, tickers):
        src = src_cls()
        ex = MagicMock()
        ex.markets = markets
        ex.fetch_tickers = AsyncMock(return_value=tickers)
        src._exchange = ex
        return src

    async def test_maps_filters_dedups_skips_zero(self, src_cls) -> None:
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "BTC/USDT": _eth_perp_market(),  # normalises to BTCUSDT too -> dedup
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),  # filtered out
            "SOL/USDT:USDT": _eth_perp_market(),  # zero bid -> skipped
        }
        tickers = {
            "BTC/USDT:USDT": {"bid": 100.0, "ask": 100.1},
            "BTC/USDT": {"bid": 99.0, "ask": 99.1},
            "ETH/USDT:USDT-260626": {"bid": 2000.0, "ask": 2001.0},
            "SOL/USDT:USDT": {"bid": 0, "ask": 50.0},
        }
        ba = await self._src(src_cls, markets, tickers)._fetch_bulk_bid_ask()
        assert ba == {"BTCUSDT": (100.0, 100.1)}  # first-write-wins on dedup

    async def test_except_returns_empty(self, src_cls) -> None:
        src = src_cls()
        ex = MagicMock()
        ex.markets = {}
        ex.fetch_tickers = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src._fetch_bulk_bid_ask() == {}


@pytest.mark.asyncio
class TestGateOI:
    """Gate OI = ticker info.total_size (contracts) x contractSize x last."""

    def _src(self, markets, tickers):
        src = GateCexSource()
        ex = MagicMock()
        ex.markets = markets
        ex.fetch_tickers = AsyncMock(return_value=tickers)
        src._exchange = ex
        return src

    async def test_oi_conversion_and_skips(self) -> None:
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "contractSize": 0.0001},
            "BTC/USDT": {**_eth_perp_market(), "contractSize": 1.0},  # dedup
            "ETH/USDT:USDT": {**_eth_perp_market()},  # no contractSize -> defaults to 1
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),  # filtered
            "AAA/USDT:USDT": _eth_perp_market(),  # no total_size -> skip
            "BBB/USDT:USDT": {
                **_eth_perp_market(),
                "contractSize": 1.0,
            },  # last None -> skip
            "CCC/USDT:USDT": {
                **_eth_perp_market(),
                "contractSize": 1.0,
            },  # zero OI -> skip
        }
        tickers = {
            "BTC/USDT:USDT": {"last": 70000.0, "info": {"total_size": "1000000"}},
            "BTC/USDT": {"last": 70000.0, "info": {"total_size": "999"}},
            "ETH/USDT:USDT": {"last": 2000.0, "info": {"total_size": "500"}},
            "ETH/USDT:USDT-260626": {"last": 2100.0, "info": {"total_size": "9"}},
            "AAA/USDT:USDT": {"last": 1.0, "info": {}},
            "BBB/USDT:USDT": {"info": {"total_size": "10"}},
            "CCC/USDT:USDT": {"last": 1.0, "info": {"total_size": "0"}},
        }
        oi = await self._src(markets, tickers)._fetch_bulk_oi()
        assert oi["BTCUSDT"] == pytest.approx(1000000 * 0.0001 * 70000)
        assert oi["ETHUSDT"] == pytest.approx(500 * 1.0 * 2000)  # contractSize defaulted to 1
        assert set(oi) == {"BTCUSDT", "ETHUSDT"}

    async def test_except_returns_empty(self) -> None:
        src = GateCexSource()
        ex = MagicMock()
        ex.markets = {}
        ex.fetch_tickers = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src._fetch_bulk_oi() == {}


@pytest.mark.asyncio
class TestHtxOIAndIntervals:
    def _src(self, *, markets, ois=None):
        src = HtxCexSource()
        ex = MagicMock()
        ex.markets = markets
        ex.fetch_open_interests = AsyncMock(return_value=ois or {})
        src._exchange = ex
        return src

    async def test_bulk_oi_from_open_interests(self) -> None:
        markets = {
            "BTC/USDT:USDT": _eth_perp_market(),
            "ETH/USDT:USDT-260626": _eth_quarterly_market(),  # filtered
            "AAA/USDT:USDT": _eth_perp_market(),  # no value -> skip
            "BBB/USDT:USDT": _eth_perp_market(),  # zero -> skip
        }
        ois = {
            "BTC/USDT:USDT": {"openInterestValue": 2.5e9},
            "ETH/USDT:USDT-260626": {"openInterestValue": 1.0e8},
            "AAA/USDT:USDT": {"openInterestAmount": 100},
            "BBB/USDT:USDT": {"openInterestValue": 0},
        }
        oi = await self._src(markets=markets, ois=ois)._fetch_bulk_oi()
        assert oi == {"BTCUSDT": pytest.approx(2.5e9)}

    async def test_bulk_oi_except_returns_empty(self) -> None:
        src = HtxCexSource()
        ex = MagicMock()
        ex.markets = {}
        ex.fetch_open_interests = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src._fetch_bulk_oi() == {}

    async def test_prefetch_intervals_from_settlement_period(self) -> None:
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "info": {"settlement_period": "8"}},
            "ETH/USDT:USDT": {
                **_eth_perp_market(),
                "info": {"settlement_period": 4},
            },  # int
            "ETH/USDT:USDT-260626": {
                **_eth_quarterly_market(),
                "info": {"settlement_period": "8"},
            },  # filtered
            "AAA/USDT:USDT": {**_eth_perp_market(), "info": {}},  # missing -> skip
            "BBB/USDT:USDT": {
                **_eth_perp_market(),
                "info": {"settlement_period": "n/a"},
            },  # non-digit -> skip
        }
        src = self._src(markets=markets)
        await src._prefetch_intervals()
        assert src._prefetched_intervals == {"BTCUSDT": 8, "ETHUSDT": 4}


# Phemex: the v3 bulk ticker drives funding, prices, OI AND quotes


@pytest.mark.asyncio
class TestPhemex:
    def _src(self, *, markets, rows):
        src = PhemexCexSource()
        ex = MagicMock()
        ex.markets = markets
        # v3 is fetched directly: ccxt exposes no implicit method past v2.
        ex.fetch = AsyncMock(return_value={"result": rows})
        src._exchange = ex
        return src

    def _markets(self):
        return {
            "BTC/USDT:USDT": {**_eth_perp_market(), "id": "BTCUSDT"},
            "ETH/USDT:USDT": {**_eth_perp_market(), "id": "ETHUSDT"},
            "ETH/USDT:USDT-260626": {
                **_eth_quarterly_market(),
                "id": "ETHUSDT260626",
            },  # filtered
        }

    async def test_funding_parse_interval_filter_dedup(self) -> None:
        rows = [
            {"symbol": "BTCUSDT", "fundingRateRr": "0.00005"},
            {"symbol": "ETHUSDT", "fundingRateRr": "0.0002"},
            {
                "symbol": "ETHUSDT260626",
                "fundingRateRr": "0.9",
            },  # quarterly id not in map
            {"symbol": "NOPE", "fundingRateRr": "0.1"},  # not in markets
            {"symbol": "BTCUSDT", "fundingRateRr": "0.99"},  # dedup -> ignored
        ]
        src = self._src(markets=self._markets(), rows=rows)
        src._prefetched_intervals = {"BTCUSDT": 8, "ETHUSDT": 4}
        fr = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))
        by = {r.symbol: r for r in fr}
        assert set(by) == {"BTCUSDT", "ETHUSDT"}
        assert by["BTCUSDT"].rate == pytest.approx(0.00005)
        assert by["BTCUSDT"].rate_8h == pytest.approx(0.00005)  # 8h: no scale
        assert by["ETHUSDT"].interval_hours == 4
        assert by["ETHUSDT"].rate_8h == pytest.approx(0.0002 * 2)  # 4h -> x2
        assert by["BTCUSDT"].exchange == "phemex"

    async def test_funding_default_interval_skips_missing_and_nonnumeric(self) -> None:
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "id": "BTCUSDT"},
            "AAA/USDT:USDT": {**_eth_perp_market(), "id": "AAAUSDT"},
            "BBB/USDT:USDT": {**_eth_perp_market(), "id": "BBBUSDT"},
        }
        rows = [
            {
                "symbol": "BTCUSDT",
                "fundingRateRr": "0.0001",
            },  # no prefetch -> default 8
            {"symbol": "AAAUSDT"},  # no fundingRateRr -> skip
            {"symbol": "BBBUSDT", "fundingRateRr": "n/a"},  # non-numeric -> skip
        ]
        src = self._src(markets=markets, rows=rows)
        fr = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))
        assert {r.symbol for r in fr} == {"BTCUSDT"}
        assert fr[0].interval_hours == 8

    async def test_funding_except_returns_empty(self) -> None:
        src = PhemexCexSource()
        ex = MagicMock()
        ex.markets = {}
        ex.v2GetMdV2Ticker24hrAll = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC)) == []

    async def test_prices_close_rp_then_mark_skips_zero_missing_nonnumeric(self) -> None:
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "id": "BTCUSDT"},
            "ETH/USDT:USDT": {**_eth_perp_market(), "id": "ETHUSDT"},
            "AAA/USDT:USDT": {**_eth_perp_market(), "id": "AAAUSDT"},
            "BBB/USDT:USDT": {**_eth_perp_market(), "id": "BBBUSDT"},
            "CCC/USDT:USDT": {**_eth_perp_market(), "id": "CCCUSDT"},
        }
        rows = [
            {
                "symbol": "BTCUSDT",
                "closeRp": "73000",
                "markPriceRp": "73010",
            },  # close wins
            {"symbol": "ETHUSDT", "markPriceRp": "2000"},  # no close -> mark
            {"symbol": "AAAUSDT", "closeRp": "0"},  # zero -> skip
            {"symbol": "BBBUSDT"},  # no price field -> skip
            {"symbol": "CCCUSDT", "closeRp": "abc"},  # non-numeric -> skip
        ]
        src = self._src(markets=markets, rows=rows)
        pr = {p.symbol: p.price for p in await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))}
        assert pr == {"BTCUSDT": 73000.0, "ETHUSDT": 2000.0}

    async def test_prices_except_returns_empty(self) -> None:
        src = PhemexCexSource()
        ex = MagicMock()
        ex.markets = {}
        ex.v2GetMdV2Ticker24hrAll = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC)) == []

    async def test_bulk_oi_value_times_mark_skips(self) -> None:
        markets = {
            "BTC/USDT:USDT": {**_eth_perp_market(), "id": "BTCUSDT"},
            "AAA/USDT:USDT": {**_eth_perp_market(), "id": "AAAUSDT"},
            "BBB/USDT:USDT": {**_eth_perp_market(), "id": "BBBUSDT"},
            "CCC/USDT:USDT": {**_eth_perp_market(), "id": "CCCUSDT"},
        }
        rows = [
            {"symbol": "BTCUSDT", "openInterestRv": "3000", "markPriceRp": "73000"},
            {"symbol": "AAAUSDT", "markPriceRp": "1"},  # no OI -> skip
            {"symbol": "BBBUSDT", "openInterestRv": "5"},  # no mark -> skip
            {
                "symbol": "CCCUSDT",
                "openInterestRv": "0",
                "markPriceRp": "1",
            },  # zero -> skip
        ]
        src = self._src(markets=markets, rows=rows)
        oi = await src._fetch_bulk_oi()
        assert oi == {"BTCUSDT": pytest.approx(3000 * 73000)}

    async def test_bulk_oi_except_returns_empty(self) -> None:
        src = PhemexCexSource()
        ex = MagicMock()
        ex.markets = {}
        ex.v2GetMdV2Ticker24hrAll = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src._fetch_bulk_oi() == {}

    async def test_prefetch_intervals_from_funding_interval_seconds(self) -> None:
        markets = {
            "BTC/USDT:USDT": {
                **_eth_perp_market(),
                "id": "BTCUSDT",
                "info": {"fundingInterval": "28800"},
            },  # 8h
            "ETH/USDT:USDT": {
                **_eth_perp_market(),
                "id": "ETHUSDT",
                "info": {"fundingInterval": 14400},
            },  # 4h int
            "ETH/USDT:USDT-260626": {
                **_eth_quarterly_market(),
                "info": {"fundingInterval": "28800"},
            },  # filtered
            "AAA/USDT:USDT": {
                **_eth_perp_market(),
                "id": "AAAUSDT",
                "info": {},
            },  # missing -> skip
            "BBB/USDT:USDT": {
                **_eth_perp_market(),
                "id": "BBBUSDT",
                "info": {"fundingInterval": "n/a"},
            },  # non-digit
        }
        src = PhemexCexSource()
        ex = MagicMock()
        ex.markets = markets
        src._exchange = ex
        await src._prefetch_intervals()
        assert src._prefetched_intervals == {"BTCUSDT": 8, "ETHUSDT": 4}


# Backpack: USDC-only, funding/prices/OI via implicit markPrices/openInterest


@pytest.mark.asyncio
class TestBackpack:
    def _src(self, *, markets, mark_prices, open_interest=None):
        src = BackpackCexSource()
        ex = MagicMock()
        ex.markets = markets
        ex.publicGetApiV1MarkPrices = AsyncMock(return_value=mark_prices)
        ex.publicGetApiV1OpenInterest = AsyncMock(return_value=open_interest or [])
        src._exchange = ex
        return src

    def _markets(self):
        # USDC-settled perps; base _normalise_symbol -> BASEUSDT, id is native.
        return {
            "SOL/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "expiry": None,
                "id": "SOL_USDC_PERP",
            },
            "BTC/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "expiry": None,
                "id": "BTC_USDC_PERP",
            },
        }

    async def test_funding_from_markprices_usdc_normalised(self) -> None:
        rows = [
            {"symbol": "SOL_USDC_PERP", "fundingRate": "0.0000125", "markPrice": "82"},
            {"symbol": "BTC_USDC_PERP", "fundingRate": "-0.0001", "markPrice": "73000"},
            {
                "symbol": "NOPE_USDC_PERP",
                "fundingRate": "0.9",
                "markPrice": "1",
            },  # not in markets
            {
                "symbol": "SOL_USDC_PERP",
                "fundingRate": "0.5",
                "markPrice": "82",
            },  # dedup
        ]
        src = self._src(markets=self._markets(), mark_prices=rows)
        src._prefetched_intervals = {"SOLUSDT": 1, "BTCUSDT": 1}
        fr = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))
        by = {r.symbol: r for r in fr}
        assert set(by) == {"SOLUSDT", "BTCUSDT"}
        assert by["SOLUSDT"].interval_hours == 1
        assert by["SOLUSDT"].rate == pytest.approx(0.0000125)
        assert by["SOLUSDT"].rate_8h == pytest.approx(0.0000125 * 8)  # 1h -> x8
        assert by["BTCUSDT"].exchange == "backpack"

    async def test_funding_default_interval_and_skips(self) -> None:
        rows = [
            {
                "symbol": "SOL_USDC_PERP",
                "fundingRate": "0.0000125",
            },  # no prefetch -> default 1
            {"symbol": "BTC_USDC_PERP"},  # no fundingRate -> skip
        ]
        src = self._src(markets=self._markets(), mark_prices=rows)
        fr = await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC))
        assert {r.symbol for r in fr} == {"SOLUSDT"}
        assert fr[0].interval_hours == 1
        assert fr[0].rate_8h == pytest.approx(0.0000125 * 8)

    async def test_funding_nonnumeric_skipped(self) -> None:
        rows = [{"symbol": "SOL_USDC_PERP", "fundingRate": "n/a"}]
        src = self._src(markets=self._markets(), mark_prices=rows)
        assert await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC)) == []

    async def test_funding_except_returns_empty(self) -> None:
        src = BackpackCexSource()
        ex = MagicMock()
        ex.markets = self._markets()
        ex.publicGetApiV1MarkPrices = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src.fetch_funding_rates(datetime(2026, 4, 27, tzinfo=UTC)) == []

    async def test_prices_from_markprice_skips_zero_missing_nonnumeric(self) -> None:
        markets = {
            **self._markets(),
            "ETH/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "expiry": None,
                "id": "ETH_USDC_PERP",
            },
            "AAA/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "expiry": None,
                "id": "AAA_USDC_PERP",
            },
        }
        rows = [
            {"symbol": "SOL_USDC_PERP", "markPrice": "82"},
            {"symbol": "BTC_USDC_PERP", "markPrice": "0"},  # zero -> skip
            {"symbol": "ETH_USDC_PERP"},  # missing -> skip
            {"symbol": "AAA_USDC_PERP", "markPrice": "abc"},  # non-numeric -> skip
        ]
        src = self._src(markets=markets, mark_prices=rows)
        pr = {p.symbol: p.price for p in await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC))}
        assert pr == {"SOLUSDT": 82.0}

    async def test_prices_except_returns_empty(self) -> None:
        src = BackpackCexSource()
        ex = MagicMock()
        ex.markets = self._markets()
        ex.publicGetApiV1MarkPrices = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src.fetch_prices(datetime(2026, 4, 27, tzinfo=UTC)) == []

    async def test_bulk_oi_openinterest_times_mark(self) -> None:
        marks = [
            {"symbol": "SOL_USDC_PERP", "markPrice": "82"},
            {"symbol": "BTC_USDC_PERP", "markPrice": "73000"},
        ]
        oi = [
            {"symbol": "SOL_USDC_PERP", "openInterest": "1000"},  # 1000*82
            {"symbol": "BTC_USDC_PERP", "openInterest": "0"},  # zero -> skip
            {"symbol": "NOPE_USDC_PERP", "openInterest": "5"},  # not in markets -> skip
        ]
        src = self._src(markets=self._markets(), mark_prices=marks, open_interest=oi)
        out = await src._fetch_bulk_oi()
        assert out == {"SOLUSDT": pytest.approx(1000 * 82)}

    async def test_bulk_oi_skips_when_mark_missing(self) -> None:
        marks = [{"symbol": "SOL_USDC_PERP", "markPrice": "82"}]  # BTC mark missing
        oi = [
            {"symbol": "SOL_USDC_PERP", "openInterest": "10"},
            {"symbol": "BTC_USDC_PERP", "openInterest": "5"},  # no mark -> skip
        ]
        src = self._src(markets=self._markets(), mark_prices=marks, open_interest=oi)
        out = await src._fetch_bulk_oi()
        assert out == {"SOLUSDT": pytest.approx(10 * 82)}

    async def test_bulk_oi_except_returns_empty(self) -> None:
        src = BackpackCexSource()
        ex = MagicMock()
        ex.markets = self._markets()
        ex.publicGetApiV1MarkPrices = AsyncMock(side_effect=RuntimeError("boom"))
        src._exchange = ex
        assert await src._fetch_bulk_oi() == {}

    async def test_prefetch_intervals_ms_to_hours(self) -> None:
        markets = {
            "SOL/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "id": "SOL_USDC_PERP",
                "info": {"fundingInterval": "3600000"},
            },  # 1h
            "BTC/USDC:USDC": {
                "linear": True,
                "swap": True,
                "settle": "USDC",
                "id": "BTC_USDC_PERP",
                "info": {"fundingInterval": 14400000},
            },  # 4h int
            "SPOT/USDC": {
                "linear": False,
                "swap": False,
                "info": {"fundingInterval": "3600000"},
            },  # not perp
            "AAA/USDC:USDC": {
                "linear": True,
                "swap": True,
                "id": "AAA_USDC_PERP",
                "info": {},
            },  # missing
            "BBB/USDC:USDC": {
                "linear": True,
                "swap": True,
                "id": "BBB_USDC_PERP",
                "info": {"fundingInterval": "n/a"},
            },  # non-digit
        }
        src = BackpackCexSource()
        ex = MagicMock()
        ex.markets = markets
        src._exchange = ex
        await src._prefetch_intervals()
        assert src._prefetched_intervals == {"SOLUSDT": 1, "BTCUSDT": 4}


# MexcCexSource


_TS = datetime(2026, 6, 1, tzinfo=UTC)


def _mexc_ticker(
    *, funding: str | None = "0.00005", last: float = 100.0, hold: str = "1000", bid: float = 99.9, ask: float = 100.1
) -> dict[str, Any]:
    info: dict[str, Any] = {"holdVol": hold}
    if funding is not None:
        info["fundingRate"] = funding
    return {"last": last, "bid": bid, "ask": ask, "info": info}


def _mexc_market(contract_size: float = 0.01) -> dict[str, Any]:
    m = _eth_perp_market()
    m["contractSize"] = contract_size
    return m


class _FakeFundingResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeFundingResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self) -> Any:
        return self._payload


class _FakeFundingSession:
    """Async-CM session whose get() returns an async-CM response."""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeFundingSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str) -> _FakeFundingResp:
        return _FakeFundingResp(self._payload)


class TestMexcFundingRates:
    @pytest.mark.asyncio
    async def test_funding_from_bulk_endpoint_per_contract_interval(self) -> None:
        # MEXC has no ccxt bulk fetch_funding_rates; rate + collectCycle come
        # from the bulk /contract/funding_rate endpoint.
        src = MexcCexSource()
        src._fetch_bulk_funding = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"symbol": "GUA_USDT", "fundingRate": 0.000605, "collectCycle": 4},
                {"symbol": "BTC_USDT", "fundingRate": 0.00005, "collectCycle": 8},
                {"symbol": "NOCYCLE_USDT", "fundingRate": 0.0001},  # missing cycle -> default 8h
            ]
        )

        recs = await src.fetch_funding_rates(_TS)

        by = {r.symbol: r for r in recs}
        assert set(by) == {"GUAUSDT", "BTCUSDT", "NOCYCLEUSDT"}
        # GUA 4h -> rate_8h = rate * 8/4 = 2x
        assert by["GUAUSDT"].interval_hours == 4
        assert by["GUAUSDT"].rate_8h == pytest.approx(0.00121)
        # BTC 8h -> rate_8h == rate
        assert by["BTCUSDT"].interval_hours == 8
        assert by["BTCUSDT"].rate_8h == pytest.approx(0.00005)
        # missing collectCycle -> default 8h
        assert by["NOCYCLEUSDT"].interval_hours == 8

    @pytest.mark.asyncio
    async def test_funding_skips_non_usdt_bad_rate_and_dedups(self) -> None:
        src = MexcCexSource()
        src._fetch_bulk_funding = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"symbol": "BTC_USD", "fundingRate": 0.001, "collectCycle": 8},  # not _USDT -> skip
                {"symbol": "ETH_USDT", "fundingRate": "nan-ish", "collectCycle": 8},  # bad rate -> skip
                {"symbol": "GUA_USDT", "fundingRate": None, "collectCycle": 4},  # None rate -> skip
                {"symbol": "SOL_USDT", "fundingRate": 0.0002, "collectCycle": 4},
                {"symbol": "SOL_USDT", "fundingRate": 0.0009, "collectCycle": 4},  # dup -> first wins
                {"nope": 1},  # no symbol -> skip
            ]
        )

        recs = await src.fetch_funding_rates(_TS)

        assert [r.symbol for r in recs] == ["SOLUSDT"]
        assert recs[0].rate == pytest.approx(0.0002)
        assert recs[0].interval_hours == 4

    @pytest.mark.asyncio
    async def test_fetch_bulk_funding_parses_payload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import data_daemon.infrastructure.exchanges.ccxt_cex_source as mod

        payload = {"data": [{"symbol": "BTC_USDT", "collectCycle": 8}, "bad-row", {"x": 1}]}
        monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: _FakeFundingSession(payload))

        rows = await MexcCexSource()._fetch_bulk_funding()

        # non-dict rows dropped
        assert rows == [{"symbol": "BTC_USDT", "collectCycle": 8}, {"x": 1}]

    @pytest.mark.asyncio
    async def test_fetch_bulk_funding_non_dict_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import data_daemon.infrastructure.exchanges.ccxt_cex_source as mod

        monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: _FakeFundingSession(["unexpected"]))

        assert await MexcCexSource()._fetch_bulk_funding() == []


class TestMexcLiquidity:
    @pytest.mark.asyncio
    async def test_bulk_bid_ask_from_tickers(self) -> None:
        src = MexcCexSource()
        markets = {"BTC/USDT:USDT": _mexc_market()}
        tickers = {"BTC/USDT:USDT": _mexc_ticker(bid=99.5, ask=100.5)}
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        ba = await src._fetch_bulk_bid_ask()

        assert ba == {"BTCUSDT": (99.5, 100.5)}

    @pytest.mark.asyncio
    async def test_bulk_oi_from_holdvol_contractsize_price(self) -> None:
        src = MexcCexSource()
        markets = {"BTC/USDT:USDT": _mexc_market(contract_size=0.01)}
        tickers = {"BTC/USDT:USDT": _mexc_ticker(hold="2000", last=100.0)}
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        oi = await src._fetch_bulk_oi()

        # 2000 contracts * 0.01 * 100 = 2000 USD
        assert oi == {"BTCUSDT": pytest.approx(2000.0)}

    @pytest.mark.asyncio
    async def test_bulk_oi_drops_zero(self) -> None:
        src = MexcCexSource()
        markets = {"BTC/USDT:USDT": _mexc_market(contract_size=0.0)}  # 0 size -> 0 OI -> dropped
        tickers = {"BTC/USDT:USDT": _mexc_ticker(hold="2000", last=100.0)}
        src._exchange = _stub_exchange(markets=markets, tickers=tickers)

        assert await src._fetch_bulk_oi() == {}


class TestPhemexV3Fields:
    """phemex's bulk ticker moved to v3, and v3 renamed two price fields."""

    def _rows(self, **overrides):
        row = {
            "symbol": "BTCUSDT",
            "fundingRateRr": "0.0001",
            "openInterestRv": "100",
            "markRp": "60000",
            "lastRp": "60001",
            "bidRp": "59999",
            "askRp": "60002",
        }
        row.update(overrides)
        return {"BTCUSDT": row}

    @pytest.mark.asyncio
    async def test_open_interest_reads_the_v3_mark_field(self) -> None:
        src = PhemexCexSource()
        src._v2_rows = AsyncMock(return_value=self._rows())  # type: ignore[method-assign]

        result = await src._fetch_bulk_oi()

        assert result["BTCUSDT"] == pytest.approx(100 * 60000)

    @pytest.mark.asyncio
    async def test_open_interest_still_reads_the_v2_mark_field(self) -> None:
        src = PhemexCexSource()
        rows = self._rows()
        del rows["BTCUSDT"]["markRp"]
        rows["BTCUSDT"]["markPriceRp"] = "60000"
        src._v2_rows = AsyncMock(return_value=rows)  # type: ignore[method-assign]

        result = await src._fetch_bulk_oi()

        assert result["BTCUSDT"] == pytest.approx(100 * 60000)

    @pytest.mark.asyncio
    async def test_quotes_come_from_the_bulk_row_at_last(self) -> None:
        # 68% of this venue's rows reached the gate unquoted until v3.
        src = PhemexCexSource()
        src._v2_rows = AsyncMock(return_value=self._rows())  # type: ignore[method-assign]

        result = await src._fetch_bulk_bid_ask()

        assert result["BTCUSDT"] == (59999.0, 60002.0)

    @pytest.mark.asyncio
    async def test_a_one_sided_or_crossed_quote_is_dropped(self) -> None:
        src = PhemexCexSource()
        src._v2_rows = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "A": {"bidRp": "10", "askRp": "10"},
                "B": {"bidRp": "11", "askRp": "10"},
                "C": {"bidRp": "0", "askRp": "10"},
            }
        )

        assert await src._fetch_bulk_bid_ask() == {}

    @pytest.mark.asyncio
    async def test_a_quote_failure_does_not_take_the_cycle_down(self) -> None:
        src = PhemexCexSource()
        src._v2_rows = AsyncMock(side_effect=RuntimeError("gateway"))  # type: ignore[method-assign]

        assert await src._fetch_bulk_bid_ask() == {}
