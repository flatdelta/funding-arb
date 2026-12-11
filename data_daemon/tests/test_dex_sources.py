"""Tests for DEX source subclasses (OCP polymorphism)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_dex_source import (
    ApexDexSource,
    AsterDexSource,
    CcxtDexSource,
    LighterDexSource,
    PacificaDexSource,
    ParadexDexSource,
    create_dex_source,
)
from data_daemon.tests.conftest import (
    aster_book,
    lighter_row,
    pacifica_book,
    stub_aster_books,
    stub_lighter_stats,
    stub_pacifica_books,
)


_TS = datetime(2025, 6, 1, tzinfo=UTC)

# Minimal mock CCXT exchange that returns controlled data
_FUNDING_RESPONSE = {
    "ETH/USDT:USDT": {
        "fundingRate": 0.0008,
        "interval": "8h",
        "markPrice": 3000.0,
        "indexPrice": 2999.0,
    },
}


def _make_mock_exchange(
    funding: dict | None = None,
    tickers: dict | None = None,
    intervals: dict | None = None,
) -> AsyncMock:
    """Build a mock CCXT exchange with controlled responses."""
    exch = AsyncMock()
    exch.markets = {"ETH/USDT:USDT": {"base": "ETH", "quote": "USDT", "swap": True, "linear": True}}
    exch.fetch_funding_rates = AsyncMock(return_value=funding or _FUNDING_RESPONSE)
    exch.fetch_tickers = AsyncMock(return_value=tickers or {})
    exch.fetch_funding_intervals = AsyncMock(return_value=intervals or {})
    return exch


class TestLighterDexSource:
    """Lighter CCXT returns 8h-equivalent rate; rate_8h = rate as-is."""

    @pytest.mark.asyncio
    async def test_rate_8h_equals_rate(self) -> None:
        src = LighterDexSource("lighter")
        src._exchange = _make_mock_exchange()

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.rate == 0.0008
        assert r.rate_8h == 0.0008  # not multiplied
        assert r.interval_hours == 1  # actual payment interval

    @pytest.mark.asyncio
    async def test_normalize_method_directly(self) -> None:
        src = LighterDexSource("lighter")
        rate_8h, interval = src._normalize_funding_rate(0.005, "X", {})
        assert rate_8h == 0.005
        assert interval == 1

    @pytest.mark.asyncio
    async def test_bulk_oi_and_quotes_come_from_one_socket_frame(self) -> None:
        """The socket already denominates OI in USD - multiplying would be wrong."""
        src = LighterDexSource("lighter")
        stub_lighter_stats(
            src,
            {
                "ETHUSDT": lighter_row("ETH", bid="1854.52", ask="1854.60", oi="92464159"),
                "BIRBUSDT": lighter_row("BIRB", bid="0", ask="0", oi="1200"),
            },
        )

        records = {r.symbol: r for r in await src.fetch_liquidity(_TS)}

        eth = records["ETHUSDT"]
        assert eth.oi_usd == pytest.approx(92_464_159)
        assert eth.best_bid == pytest.approx(1854.52)
        assert eth.best_ask == pytest.approx(1854.60)
        # A one-sided market keeps its OI but publishes no spread.
        assert records["BIRBUSDT"].best_bid == 0.0
        assert records["BIRBUSDT"].bid_ask_pct == 0.0

    @pytest.mark.asyncio
    async def test_bulk_oi_falls_back_to_rest_when_the_socket_is_down(self) -> None:
        src = LighterDexSource("lighter")
        stub_lighter_stats(src, None)
        src._exchange = _make_mock_exchange(
            tickers={
                "ETH/USDC:USDC": {
                    "last": 3000.0,
                    "info": {"open_interest": "39559.3278"},
                },
                "BTC/USDC:USDC": {
                    "last": 60_000.0,
                    "info": {"open_interest": "100"},
                },
                "NOOI/USDC:USDC": {
                    "last": 1.0,
                    "info": {},
                },
            }
        )

        oi = await src._fetch_bulk_oi()

        assert oi["ETHUSDT"] == pytest.approx(39559.3278 * 3000)  # base x price
        assert oi["BTCUSDT"] == pytest.approx(100 * 60_000)
        assert "NOOIUSDT" not in oi  # missing open_interest -> skipped

    @pytest.mark.asyncio
    async def test_predicted_rate_is_none_when_mark_index_missing(self) -> None:
        """Lighter fetch_funding_rates does not expose markPrice/indexPrice."""
        src = LighterDexSource("lighter")
        src._exchange = _make_mock_exchange(
            funding={
                "ETH/USDC:USDC": {
                    "fundingRate": 0.0008,
                    "interval": None,
                    "markPrice": None,
                    "indexPrice": None,
                }
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        assert records[0].predicted_rate is None

    @pytest.mark.asyncio
    async def test_a_dead_socket_still_yields_records_without_quotes(self) -> None:
        """Degraded, not absent: the REST fallback keeps OI rows flowing."""
        src = LighterDexSource("lighter")
        stub_lighter_stats(src, None)
        src._exchange = _make_mock_exchange(
            tickers={
                "ETH/USDC:USDC": {
                    "last": 3000.0,
                    "info": {"open_interest": "10"},
                }
            }
        )

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        rec = records[0]
        assert rec.symbol == "ETHUSDT"
        assert rec.exchange == "lighter"
        assert rec.oi_usd == pytest.approx(30_000)
        assert rec.best_bid == 0.0
        assert rec.best_ask == 0.0
        assert rec.bid_ask_pct == 0.0

    @pytest.mark.asyncio
    async def test_fetch_orderbook_depth_returns_real_bid_ask_for_usdc_market(self) -> None:
        """Enrichment via fetch_order_book gives real bid/ask + depth for USDC perps."""
        src = LighterDexSource("lighter")
        mock_exch = AsyncMock()
        mock_exch.markets = {
            "ETH/USDC:USDC": {
                "base": "ETH",
                "quote": "USDC",
                "swap": True,
                "linear": True,
            }
        }
        mock_exch.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[2999.0, 1.0], [2998.0, 2.0]],
                "asks": [[3001.0, 1.0], [3002.0, 2.0]],
            }
        )
        # _fetch_single_oi falls back to base default (0.0); no extra calls expected.
        src._exchange = mock_exch

        rec = await src.fetch_orderbook_depth("ETHUSDT", _TS, depth_range_pct=1.0)

        assert rec is not None
        assert rec.symbol == "ETHUSDT"
        assert rec.best_bid == 2999.0
        assert rec.best_ask == 3001.0
        assert rec.bid_ask_pct == pytest.approx((3001.0 - 2999.0) / 3000.0 * 100)
        assert rec.depth_usd > 0

    @pytest.mark.asyncio
    async def test_bulk_oi_populates_single_oi_cache(self) -> None:
        src = LighterDexSource("lighter")
        stub_lighter_stats(
            src,
            {
                "ETHUSDT": lighter_row("ETH", oi="30000"),
                "BTCUSDT": lighter_row("BTC", oi="30000"),
            },
        )
        assert src._bulk_oi_cache == {}
        assert await src._fetch_single_oi("ETHUSDT") == 0.0

        await src._fetch_bulk_oi()

        assert src._bulk_oi_cache["ETHUSDT"] == pytest.approx(30_000)
        assert src._bulk_oi_cache["BTCUSDT"] == pytest.approx(30_000)
        # _fetch_single_oi now reads from the cache instead of returning base 0.0.
        assert await src._fetch_single_oi("ETHUSDT") == pytest.approx(30_000)
        assert await src._fetch_single_oi("BTCUSDT") == pytest.approx(30_000)
        # Cache miss for symbols not in bulk falls back to 0.0.
        assert await src._fetch_single_oi("UNKNOWNUSDT") == 0.0

    @pytest.mark.asyncio
    async def test_fetch_orderbook_depth_carries_oi_from_bulk_cache(self) -> None:
        """End-to-end: enriched record carries OI from the bulk-OI cache."""
        src = LighterDexSource("lighter")
        mock_exch = AsyncMock()
        mock_exch.markets = {
            "ETH/USDC:USDC": {
                "base": "ETH",
                "quote": "USDC",
                "swap": True,
                "linear": True,
            }
        }
        mock_exch.fetch_order_book = AsyncMock(
            return_value={
                "bids": [[2999.0, 1.0]],
                "asks": [[3001.0, 1.0]],
            }
        )
        src._exchange = mock_exch
        stub_lighter_stats(src, {"ETHUSDT": lighter_row("ETH", oi="30000")})

        # Populates cache.
        await src.fetch_liquidity(_TS)
        # Must reuse cached OI.
        rec = await src.fetch_orderbook_depth("ETHUSDT", _TS, depth_range_pct=1.0)

        assert rec is not None
        assert rec.oi_usd == pytest.approx(30_000)
        assert rec.best_bid == 2999.0
        assert rec.best_ask == 3001.0

    @pytest.mark.asyncio
    async def test_symbol_normalization_for_usdc_quote(self) -> None:
        """Lighter markets are USDC-quoted; normaliser produces canonical *USDT symbols."""
        src = LighterDexSource("lighter")
        src._exchange = _make_mock_exchange(
            funding={
                "ETHFI/USDC:USDC": {
                    "fundingRate": 0.0001,
                    "interval": None,
                    "markPrice": None,
                    "indexPrice": None,
                },
                "BTC/USDC:USDC": {
                    "fundingRate": 0.0002,
                    "interval": None,
                    "markPrice": None,
                    "indexPrice": None,
                },
            }
        )

        records = await src.fetch_funding_rates(_TS)

        symbols = {r.symbol for r in records}
        assert symbols == {"ETHFIUSDT", "BTCUSDT"}


class TestPacificaDexSource:
    """Pacifica: CCXT reports the per-hour rate (interval='1h'); rate_8h = rate * 8."""

    @pytest.mark.asyncio
    async def test_rate_8h_is_rate_times_8(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange(
            funding={
                "ETH/USDC:USDC": {
                    "fundingRate": 0.0008,
                    "interval": "1h",
                    "markPrice": None,
                    "indexPrice": None,
                }
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.rate == 0.0008
        assert r.rate_8h == pytest.approx(0.0064)  # hourly rate x 8
        assert r.interval_hours == 1

    @pytest.mark.asyncio
    async def test_normalize_method_directly(self) -> None:
        src = PacificaDexSource("pacifica")
        rate_8h, interval = src._normalize_funding_rate(0.005, "X", {})
        assert rate_8h == pytest.approx(0.04)
        assert interval == 1

    @pytest.mark.asyncio
    async def test_bulk_oi_uses_info_open_interest_x_last_price(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange(
            tickers={
                "ETH/USDC:USDC": {"last": 2000.0, "info": {"open_interest": "50"}},
                "BTC/USDC:USDC": {"last": 60_000.0, "info": {"open_interest": "1.5"}},
                "USD0G/USDC:USDC": {"last": 1.0, "info": {"open_interest": "100"}},  # USD-indexed -> skipped
                "NOOI/USDC:USDC": {"last": 1.0, "info": {}},  # missing OI -> skipped
            }
        )

        oi = await src._fetch_bulk_oi()

        assert oi["ETHUSDT"] == pytest.approx(50 * 2000)
        assert oi["BTCUSDT"] == pytest.approx(1.5 * 60_000)
        assert "NOOIUSDT" not in oi

    @pytest.mark.asyncio
    async def test_bulk_oi_swallows_fetch_error(self) -> None:
        """A flaky fetch_tickers must not crash the tick - returns empty OI."""
        src = PacificaDexSource("pacifica")
        mock_exch = AsyncMock()
        mock_exch.fetch_tickers = AsyncMock(side_effect=ConnectionError("timeout"))
        src._exchange = mock_exch

        oi = await src._fetch_bulk_oi()

        assert oi == {}
        assert src._bulk_oi_cache == {}

    @pytest.mark.asyncio
    async def test_bulk_oi_populates_single_oi_cache(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange(
            tickers={"ETH/USDC:USDC": {"last": 2000.0, "info": {"open_interest": "10"}}}
        )
        assert await src._fetch_single_oi("ETHUSDT") == 0.0  # cold start

        await src._fetch_bulk_oi()

        assert await src._fetch_single_oi("ETHUSDT") == pytest.approx(20_000)
        assert await src._fetch_single_oi("UNKNOWNUSDT") == 0.0  # cache miss

    @pytest.mark.asyncio
    async def test_symbol_normalization_for_usdc_quote(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange(
            funding={
                "HYPE/USDC:USDC": {"fundingRate": 0.0001, "interval": "1h"},
                "BTC/USDC:USDC": {"fundingRate": 0.0002, "interval": "1h"},
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert {r.symbol for r in records} == {"HYPEUSDT", "BTCUSDT"}


class TestApexDexSource:
    """Apex Omni: funding from fetch_tickers() info.fundingRate (hourly); OI from info.openInterest x
    last price (cached for enrichment).
    """

    @pytest.mark.asyncio
    async def test_funding_from_tickers_hourly_to_8h(self) -> None:
        src = ApexDexSource("apex")
        src._exchange = _make_mock_exchange(
            tickers={
                "BTC/USDT:USDT": {
                    "last": 70000.0,
                    "info": {"fundingRate": "0.0001", "markPrice": "70010", "indexPrice": "70000"},
                }
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.symbol == "BTCUSDT"
        assert r.rate == pytest.approx(0.0001)
        assert r.rate_8h == pytest.approx(0.0008)
        assert r.interval_hours == 1
        # mark/index premium is not a forecast -> predicted_rate is always None
        assert r.predicted_rate is None

    @pytest.mark.asyncio
    async def test_funding_skips_usd_indexed_missing_and_bad_rate(self) -> None:
        src = ApexDexSource("apex")
        src._exchange = _make_mock_exchange(
            tickers={
                "BTC/USDT:USDT": {"info": {"fundingRate": "0.0001"}},
                "EURUSD/USDT:USDT": {"info": {"fundingRate": "0.0001"}},  # base ends USD -> skip
                "ETH/USDT:USDT": {"info": {}},  # no fundingRate -> skip
                "SOL/USDT:USDT": {"info": {"fundingRate": "oops"}},  # unparsable -> skip
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert {r.symbol for r in records} == {"BTCUSDT"}
        assert records[0].predicted_rate is None  # mark/index absent

    @pytest.mark.asyncio
    async def test_predicted_none_on_bad_mark_index(self) -> None:
        src = ApexDexSource("apex")
        src._exchange = _make_mock_exchange(
            tickers={
                "BTC/USDT:USDT": {"info": {"fundingRate": "0.0001", "markPrice": "x", "indexPrice": "70000"}},
            }
        )

        records = await src.fetch_funding_rates(_TS)
        assert records[0].predicted_rate is None

    @pytest.mark.asyncio
    async def test_bulk_oi_and_cache(self) -> None:
        src = ApexDexSource("apex")
        src._exchange = _make_mock_exchange(
            tickers={
                "BTC/USDT:USDT": {"last": 70000.0, "info": {"openInterest": "2"}},
                "NOOI/USDT:USDT": {"last": 1.0, "info": {}},  # no OI -> skip
            }
        )

        oi = await src._fetch_bulk_oi()

        assert oi["BTCUSDT"] == pytest.approx(140_000)
        assert "NOOIUSDT" not in oi
        # cache reused by enrichment
        assert await src._fetch_single_oi("BTCUSDT") == pytest.approx(140_000)
        assert await src._fetch_single_oi("MISSINGUSDT") == 0.0

    @pytest.mark.asyncio
    async def test_bulk_oi_swallows_fetch_error(self) -> None:
        src = ApexDexSource("apex")
        mock_exch = AsyncMock()
        mock_exch.fetch_tickers = AsyncMock(side_effect=ConnectionError("timeout"))
        src._exchange = mock_exch

        assert await src._fetch_bulk_oi() == {}


class TestAsterDexSource:
    """Aster: per-token intervals via separate fetch_funding_intervals() call."""

    @pytest.mark.asyncio
    async def test_uses_prefetched_intervals(self) -> None:
        src = AsterDexSource("aster")
        src._exchange = _make_mock_exchange(
            intervals={
                "ETH/USDT:USDT": {"interval": "4h"},
            },
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        # rate=0.0008, interval=4h -> rate_8h = 0.0008 * (8/4) = 0.0016
        assert r.rate_8h == pytest.approx(0.0016)
        assert r.interval_hours == 4

    @pytest.mark.asyncio
    async def test_pre_fetch_hook_called(self) -> None:
        src = AsterDexSource("aster")
        mock_exch = _make_mock_exchange(
            intervals={"ETH/USDT:USDT": {"interval": "8h"}},
        )
        src._exchange = mock_exch

        await src.fetch_funding_rates(_TS)

        mock_exch.fetch_funding_intervals.assert_called_once()

    @pytest.mark.asyncio
    async def test_fallback_when_interval_fetch_fails(self) -> None:
        src = AsterDexSource("aster")
        mock_exch = _make_mock_exchange()
        mock_exch.fetch_funding_intervals = AsyncMock(
            side_effect=ConnectionError("timeout"),
        )
        src._exchange = mock_exch

        # Should not crash - falls back to default interval (8)
        records = await src.fetch_funding_rates(_TS)
        assert len(records) == 1
        assert records[0].interval_hours == 8


class TestParadexDexSource:
    """Paradex: fetchFundingRates not supported, uses fetch_tickers()."""

    @pytest.mark.asyncio
    async def test_extracts_rate_from_tickers(self) -> None:
        src = ParadexDexSource("paradex")
        src._exchange = _make_mock_exchange(
            tickers={
                "ETH/USDT:USDT": {
                    "info": {"funding_rate": "0.0003"},
                    "last": 3000.0,
                    "bid": 2999.0,
                    "ask": 3001.0,
                },
            },
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.symbol == "ETHUSDT"
        assert r.rate == pytest.approx(0.0003)
        assert r.rate_8h == pytest.approx(0.0003)  # Paradex is 8h native
        assert r.interval_hours == 8

    @pytest.mark.asyncio
    async def test_does_not_call_fetch_funding_rates(self) -> None:
        src = ParadexDexSource("paradex")
        mock_exch = _make_mock_exchange(
            tickers={"ETH/USDT:USDT": {"info": {"funding_rate": "0.001"}, "last": 1}},
        )
        src._exchange = mock_exch

        await src.fetch_funding_rates(_TS)

        mock_exch.fetch_funding_rates.assert_not_called()
        mock_exch.fetch_tickers.assert_called_once()


class TestBaseCcxtDexSource:
    """Default base class: parse interval from data dict."""

    @pytest.mark.asyncio
    async def test_standard_normalization(self) -> None:
        src = CcxtDexSource("generic_dex")
        src._exchange = _make_mock_exchange()

        records = await src.fetch_funding_rates(_TS)

        r = records[0]
        # rate=0.0008, interval="8h" -> rate_8h = 0.0008 * (8/8) = 0.0008
        assert r.rate_8h == pytest.approx(0.0008)
        assert r.interval_hours == 8

    @pytest.mark.asyncio
    async def test_4h_interval_doubles_rate(self) -> None:
        src = CcxtDexSource("generic_dex")
        src._exchange = _make_mock_exchange(
            funding={
                "BTC/USDT:USDT": {
                    "fundingRate": 0.001,
                    "interval": "4h",
                },
            },
        )

        records = await src.fetch_funding_rates(_TS)

        r = records[0]
        # rate=0.001, interval=4h -> rate_8h = 0.001 * (8/4) = 0.002
        assert r.rate_8h == pytest.approx(0.002)


class TestDexSourceRegistry:
    """create_dex_source() returns the correct subclass."""

    def test_lighter_returns_subclass(self) -> None:
        src = create_dex_source("lighter")
        assert isinstance(src, LighterDexSource)

    def test_aster_returns_subclass(self) -> None:
        src = create_dex_source("aster")
        assert isinstance(src, AsterDexSource)

    def test_paradex_returns_subclass(self) -> None:
        src = create_dex_source("paradex")
        assert isinstance(src, ParadexDexSource)

    def test_pacifica_returns_subclass(self) -> None:
        src = create_dex_source("pacifica")
        assert isinstance(src, PacificaDexSource)

    def test_apex_returns_subclass(self) -> None:
        src = create_dex_source("apex")
        assert isinstance(src, ApexDexSource)

    def test_unknown_returns_base(self) -> None:
        src = create_dex_source("some_new_dex")
        assert type(src) is CcxtDexSource


class TestDexFetchPricesReloadsMarkets:
    """Mid-run listings: fetch_prices must refresh the markets cache first."""

    @pytest.mark.asyncio
    async def test_fetch_prices_reloads_markets(self) -> None:
        src = CcxtDexSource("aster")
        exch = _make_mock_exchange(tickers={"CASHCAT/USDT:USDT": {"last": 0.198}})
        src._exchange = exch

        records = await src.fetch_prices(_TS)

        exch.load_markets.assert_awaited_once_with(reload=True)
        assert [r.symbol for r in records] == ["CASHCATUSDT"]

    @pytest.mark.asyncio
    async def test_reload_failure_does_not_drop_tick(self) -> None:
        src = CcxtDexSource("aster")
        exch = _make_mock_exchange(tickers={"ETH/USDT:USDT": {"last": 3000.0}})
        exch.load_markets = AsyncMock(side_effect=Exception("boom"))
        src._exchange = exch

        records = await src.fetch_prices(_TS)

        assert [r.symbol for r in records] == ["ETHUSDT"]


# ============================================================ pacifica books


class TestPacificaBulkDepth:
    """Pacifica is the only venue whose BULK pass carries depth: one socket covers its whole universe,
    so withholding the number until the capped enrichment pass would throw it away. 20 of 73 symbols
    were quoted before this landed.
    """

    @pytest.mark.asyncio
    async def test_bulk_records_carry_quotes_and_depth(self) -> None:
        src = PacificaDexSource("pacifica")
        src.depth_range_pct = 5.0
        src._exchange = _make_mock_exchange(
            tickers={"BTC/USDC:USDC": {"last": 100.0, "info": {"open_interest": "10"}}}
        )
        stub_pacifica_books(src, {"BTCUSDT": pacifica_book()})

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        rec = records[0]
        assert rec.best_bid == 100.0
        assert rec.best_ask == 100.5
        assert rec.depth_usd == pytest.approx(100.0 * 2 + 100.5 * 2)
        assert rec.oi_usd == pytest.approx(1000.0)

    @pytest.mark.asyncio
    async def test_the_configured_window_reaches_the_bulk_pass(self) -> None:
        """Nothing passes arguments there, so the factory hands the source the same setting the
        enrichment pass receives.
        """
        src = PacificaDexSource("pacifica")
        src.depth_range_pct = 0.1
        src._exchange = _make_mock_exchange(
            tickers={"BTC/USDC:USDC": {"last": 100.0, "info": {"open_interest": "10"}}}
        )
        stub_pacifica_books(
            src,
            {
                "BTCUSDT": (
                    [{"p": "100.0", "a": "2"}, {"p": "50.0", "a": "100"}],
                    [{"p": "100.02", "a": "2"}],
                )
            },
        )

        records = await src.fetch_liquidity(_TS)

        # The far bid sits outside a 0.1% band and must not be counted.
        assert records[0].depth_usd == pytest.approx(100.0 * 2 + 100.02 * 2)

    @pytest.mark.asyncio
    async def test_a_dead_socket_leaves_oi_rows_standing(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange(
            tickers={"BTC/USDC:USDC": {"last": 100.0, "info": {"open_interest": "10"}}}
        )
        stub_pacifica_books(src, None)

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        assert records[0].oi_usd == pytest.approx(1000.0)
        assert records[0].best_bid == 0.0
        assert records[0].depth_usd == 0.0

    @pytest.mark.asyncio
    async def test_enrichment_is_served_from_the_same_snapshot(self) -> None:
        """No second request: the cycle already holds every market."""
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange()
        src._bulk_oi_cache = {"BTCUSDT": 4_200.0}
        stub_pacifica_books(src, {"BTCUSDT": pacifica_book()})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.oi_usd == pytest.approx(4_200.0)
        assert rec.depth_usd == pytest.approx(100.0 * 2 + 100.5 * 2)
        src._exchange.fetch_order_book.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_absent_or_one_sided_book_enriches_nothing(self) -> None:
        src = PacificaDexSource("pacifica")
        src._exchange = _make_mock_exchange()
        stub_pacifica_books(src, {"BTCUSDT": ([], [{"p": "100.5", "a": "2"}])})

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None
        assert await src.fetch_orderbook_depth("NOPEUSDT", _TS) is None


# ============================================================ aster budget


class TestAsterSocketDepth:
    """aster is the venue we trade and its REST weight is shared with order placement - 2400 a minute
    for market data and trading together.
    """

    @staticmethod
    def _source(books: dict[str, tuple] | None) -> AsterDexSource:
        src = AsterDexSource("aster")
        src.depth_range_pct = 5.0
        src._exchange = _make_mock_exchange()
        src._fetch_bulk_bid_ask = AsyncMock(  # type: ignore[method-assign]
            return_value={"BTCUSDT": (100.0, 101.0)}
        )
        stub_aster_books(src, books)
        return src

    @pytest.mark.asyncio
    async def test_bulk_records_carry_depth(self) -> None:
        src = self._source({"BTCUSDT": aster_book()})

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.best_bid == 100.0
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)

    @pytest.mark.asyncio
    async def test_a_dead_socket_leaves_quotes_standing(self) -> None:
        src = self._source(None)

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.best_bid == 100.0
        assert rec.depth_usd == 0.0

    @pytest.mark.asyncio
    async def test_enrichment_spends_no_depth_request(self) -> None:
        """The whole point: the book is already in hand, so the shared budget goes to the bot instead."""
        src = self._source({"BTCUSDT": aster_book()})
        src._fetch_single_oi = AsyncMock(return_value=5_000.0)  # type: ignore[method-assign]

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)
        assert rec.oi_usd == pytest.approx(5_000.0)
        src._exchange.fetch_order_book.assert_not_called()

    @pytest.mark.asyncio
    async def test_enrichment_falls_back_to_rest_for_a_quiet_market(self) -> None:
        """97 of 518 markets published nothing inside the drain; a per-symbol call is cheap for exactly
        those.
        """
        src = self._source({})
        src._exchange.markets = {"BTC/USDT:USDT": {"base": "BTC", "quote": "USDT", "swap": True, "linear": True}}
        src._fetch_single_oi = AsyncMock(return_value=0.0)  # type: ignore[method-assign]
        src._exchange.fetch_order_book = AsyncMock(return_value={"bids": [[100.0, 2.0]], "asks": [[101.0, 2.0]]})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        src._exchange.fetch_order_book.assert_called_once()


class TestAsterOiPricing:
    @pytest.mark.asyncio
    async def test_price_comes_from_the_cycle_quotes(self) -> None:
        src = AsterDexSource("aster")
        src._bulk_quotes = {"BTCUSDT": (100.0, 102.0)}

        assert src._price_for_oi("BTCUSDT") == pytest.approx(101.0)

    @pytest.mark.asyncio
    async def test_price_falls_back_to_the_book(self) -> None:
        src = AsterDexSource("aster")
        stub_aster_books(src, {"BTCUSDT": aster_book(bid="200", ask="202")})

        assert src._price_for_oi("BTCUSDT") == pytest.approx(201.0)

    @pytest.mark.asyncio
    async def test_an_unpriced_symbol_reports_nothing_rather_than_guessing(self) -> None:
        src = AsterDexSource("aster")
        stub_aster_books(src, {})

        assert src._price_for_oi("BTCUSDT") == 0.0
