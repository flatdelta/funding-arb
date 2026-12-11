"""Tests for HyperliquidSource (native non-CCXT DEX adapter)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_dex_source import create_dex_source
from data_daemon.infrastructure.exchanges.hyperliquid_source import (
    HyperliquidSource,
    _is_collectible_perp_name,
    _normalize_perp_symbol,
    denormalize_to_hl_coin,
)
from data_daemon.tests.conftest import hl_book, stub_hl_books


_TS = datetime(2025, 6, 1, tzinfo=UTC)


def _src_with_post(payload: dict | list | None) -> HyperliquidSource:
    """Build a source whose ``_post`` always returns ``payload``."""
    src = HyperliquidSource()
    src._post = AsyncMock(return_value=payload)  # type: ignore[method-assign]
    return src


def _meta_and_ctx(
    universe: list[dict],
    contexts: list[dict],
) -> list:
    """Helper: shape of /info metaAndAssetCtxs response."""
    return [{"universe": universe}, contexts]


# ============================================================ funding


class TestFundingRates:
    @pytest.mark.asyncio
    async def test_basic_funding_record(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "ETH"}],
            contexts=[{"funding": "0.0001"}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.exchange == "hyperliquid"
        assert r.symbol == "ETHUSDT"
        assert r.rate == pytest.approx(0.0001)
        assert r.rate_8h == pytest.approx(0.0008)  # hourly -> 8h-equivalent
        assert r.interval_hours == 1
        assert r.predicted_rate is None  # HL premium not a forecast

    @pytest.mark.asyncio
    async def test_funding_as_float_passthrough(self) -> None:
        """``funding`` may already be a float (HL is loose on number typing)."""
        payload = _meta_and_ctx(
            universe=[{"name": "BTC"}],
            contexts=[{"funding": 0.00005}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        assert records[0].rate == pytest.approx(0.00005)
        assert records[0].rate_8h == pytest.approx(0.0004)

    @pytest.mark.asyncio
    async def test_predicted_rate_is_always_none(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "SOL"}, {"name": "DOGE"}],
            contexts=[
                {"funding": "0.0001", "premium": "0.0002"},
                {"funding": "0.0003", "premium": None},
            ],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 2
        assert all(r.predicted_rate is None for r in records)

    @pytest.mark.asyncio
    async def test_already_usdt_suffixed_name_kept_as_is(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "kPEPEUSDT"}],
            contexts=[{"funding": "0"}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert records[0].symbol == "kPEPEUSDT"

    @pytest.mark.asyncio
    async def test_truncates_when_contexts_shorter_than_universe(self) -> None:
        """Defensive: shouldn't IndexError if HL returns mismatched lengths."""
        payload = _meta_and_ctx(
            universe=[{"name": "A"}, {"name": "B"}, {"name": "C"}],
            contexts=[{"funding": "0.0001"}, {"funding": "0.0002"}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert {r.symbol for r in records} == {"AUSDT", "BUSDT"}

    @pytest.mark.asyncio
    async def test_empty_universe(self) -> None:
        src = _src_with_post(_meta_and_ctx(universe=[], contexts=[]))

        records = await src.fetch_funding_rates(_TS)

        assert records == []

    @pytest.mark.asyncio
    async def test_no_data_returns_empty(self) -> None:
        src = _src_with_post(None)

        records = await src.fetch_funding_rates(_TS)

        assert records == []

    @pytest.mark.asyncio
    async def test_short_response_returns_empty(self) -> None:
        """If HL response misses contexts, bail out cleanly."""
        src = _src_with_post([{"universe": [{"name": "ETH"}]}])

        records = await src.fetch_funding_rates(_TS)

        assert records == []


# ============================================================ prices


class TestPrices:
    @pytest.mark.asyncio
    async def test_basic_price_records(self) -> None:
        src = _src_with_post({"BTC": "60000.5", "ETH": "3000"})

        records = await src.fetch_prices(_TS)

        by_sym = {r.symbol: r for r in records}
        assert by_sym["BTCUSDT"].price == pytest.approx(60000.5)
        assert by_sym["ETHUSDT"].price == pytest.approx(3000.0)
        assert all(r.exchange == "hyperliquid" for r in records)

    @pytest.mark.asyncio
    async def test_unparseable_price_skipped(self) -> None:
        src = _src_with_post({"BTC": "60000", "BAD": "not_a_number"})

        records = await src.fetch_prices(_TS)

        symbols = {r.symbol for r in records}
        assert "BTCUSDT" in symbols
        assert "BADUSDT" not in symbols

    @pytest.mark.asyncio
    async def test_empty_response(self) -> None:
        src = _src_with_post(None)

        assert await src.fetch_prices(_TS) == []


# ============================================================ liquidity (bulk)


class TestLiquidity:
    @pytest.mark.asyncio
    async def test_oi_and_bid_ask_from_meta_and_ctxs(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "ETH"}],
            contexts=[
                {
                    "openInterest": "1000",
                    "midPx": "3000",
                    "impactPxs": ["2999", "3001"],
                }
            ],
        )
        src = _src_with_post(payload)
        # No book this cycle, so the quote falls back to impactPxs.
        stub_hl_books(src, {})

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.symbol == "ETHUSDT"
        assert r.exchange == "hyperliquid"
        assert r.oi_usd == pytest.approx(1000 * 3000)  # base * mid
        assert r.best_bid == pytest.approx(2999.0)
        assert r.best_ask == pytest.approx(3001.0)
        # bid_ask_pct = (3001-2999)/3000 * 100 ~ 0.0667
        assert r.bid_ask_pct == pytest.approx(2 / 3000 * 100, rel=1e-3)
        assert r.depth_usd == 0.0  # impactPxs carries no depth

    @pytest.mark.asyncio
    async def test_unbound_mid_px_does_not_crash_second_try(self) -> None:
        """Regression: if float(openInterest) raises, the second try-block must not NameError on
        `mid_px`.
        """
        payload = _meta_and_ctx(
            universe=[{"name": "X"}],
            contexts=[
                {
                    "openInterest": None,  # float(None) raises TypeError
                    "impactPxs": ["1.0", "1.1"],
                }
            ],
        )
        src = _src_with_post(payload)

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        assert records[0].oi_usd == 0.0
        assert records[0].best_bid == pytest.approx(1.0)
        assert records[0].best_ask == pytest.approx(1.1)

    @pytest.mark.asyncio
    async def test_missing_impact_prices_zero_bid_ask(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "Y"}],
            contexts=[{"openInterest": "10", "midPx": "100", "impactPxs": []}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_liquidity(_TS)

        r = records[0]
        assert r.oi_usd == pytest.approx(1000.0)
        assert r.best_bid == 0.0
        assert r.best_ask == 0.0
        assert r.bid_ask_pct == 0.0


# ============================================================ orderbook depth


class TestOrderbookDepth:
    @pytest.mark.asyncio
    async def test_depth_within_range(self) -> None:
        # depth_range_pct=1.0 -> +/-1% of mid (mid=100.1, band 1.001).
        payload = {
            "levels": [
                [
                    {"px": "100.0", "sz": "5"},  # in range  -> 500
                    {"px": "99.5", "sz": "10"},  # in range  -> 995
                    {"px": "98.0", "sz": "20"},  # out: 100.1-98 > 1.001
                ],
                [
                    {"px": "100.2", "sz": "4"},  # in range  -> 400.8
                    {"px": "100.5", "sz": "8"},  # in range  -> 804
                    {"px": "102.0", "sz": "15"},  # out: 102-100.1 > 1.001
                ],
            ]
        }
        src = _src_with_post(payload)

        rec = await src.fetch_orderbook_depth("ETHUSDT", _TS, depth_range_pct=1.0)

        assert rec is not None
        assert rec.best_bid == pytest.approx(100.0)
        assert rec.best_ask == pytest.approx(100.2)
        # In-range levels only: bids 500 + 995, asks 400.8 + 804.
        assert rec.depth_usd == pytest.approx(1495 + 1204.8)

    @pytest.mark.asyncio
    async def test_empty_book_is_measured_at_zero_depth(self) -> None:
        """The venue answered with an empty book - measured, depth 0, basis stamped."""
        src = _src_with_post({"levels": [[], []]})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)

    @pytest.mark.asyncio
    async def test_bad_response_returns_none(self) -> None:
        src = _src_with_post(None)

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_exception_in_post_propagates(self) -> None:
        # Genuine errors must propagate so collect_liquidity._enrich_watchlist
        # counts them via ErrorCounters (swallowing to None hid rate-limits from
        # the /health/daemon dashboard).
        src = HyperliquidSource()
        src._post = AsyncMock(side_effect=RuntimeError("network kaput"))  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="network kaput"):
            await src.fetch_orderbook_depth("BTCUSDT", _TS)


# ============================================================ factory wiring


class TestFactoryWiring:
    def test_create_dex_source_returns_native_for_hyperliquid(self) -> None:
        src = create_dex_source("hyperliquid")
        assert isinstance(src, HyperliquidSource)
        assert src.exchange_name == "hyperliquid"

    def test_native_takes_precedence_over_ccxt_registry(self) -> None:
        """Even if CCXT happened to support 'hyperliquid', native wins."""
        from data_daemon.infrastructure.exchanges.ccxt_dex_source import (
            NATIVE_DEX_REGISTRY,
        )

        assert "hyperliquid" in NATIVE_DEX_REGISTRY
        assert NATIVE_DEX_REGISTRY["hyperliquid"] is HyperliquidSource


# ============================================================ universe filtering


class TestUniverseFiltering:
    @pytest.mark.parametrize(
        "name,expected",
        [
            ("BTC", True),
            ("ETH", True),
            ("kPEPE", True),
            ("HYPE", True),
            ("#30", False),  # hyperp
            ("#1", False),
            ("xyz:TSLA", False),  # HIP-3 builder
            ("xyz:NVDA", False),
            ("foo:BAR", False),
            ("@107", False),  # spot index
            ("@1", False),
            ("PURR/USDC", False),  # spot pair
            ("HYPE/USDC", False),
            ("", False),  # defensive
        ],
    )
    def test_helper_classifies_names(self, name: str, expected: bool) -> None:
        assert _is_collectible_perp_name(name) is expected

    @pytest.mark.asyncio
    async def test_funding_skips_hyperps_hip3_and_delisted(self) -> None:
        payload = _meta_and_ctx(
            universe=[
                {"name": "BTC"},
                {"name": "#30"},  # hyperp
                {"name": "xyz:TSLA"},  # HIP-3
                {"name": "ZOMBIE", "isDelisted": True},
                {"name": "ETH"},
            ],
            contexts=[
                {"funding": "0.0001"},
                {"funding": "0.0002"},
                {"funding": "0.0003"},
                {"funding": "0"},
                {"funding": "0.0004"},
            ],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        assert {r.symbol for r in records} == {"BTCUSDT", "ETHUSDT"}

    @pytest.mark.asyncio
    async def test_prices_skip_spot_indexes_and_pairs(self) -> None:
        src = _src_with_post(
            {
                "BTC": "60000",
                "ETH": "3000",
                "#30": "0.5",  # hyperp
                "@107": "5.5",  # spot index
                "PURR/USDC": "0.001",  # spot pair
                "xyz:TSLA": "180",  # HIP-3
            }
        )

        records = await src.fetch_prices(_TS)

        symbols = {r.symbol for r in records}
        assert symbols == {"BTCUSDT", "ETHUSDT"}

    @pytest.mark.asyncio
    async def test_liquidity_skips_hyperps_hip3_and_delisted(self) -> None:
        payload = _meta_and_ctx(
            universe=[
                {"name": "BTC"},
                {"name": "#30"},
                {"name": "xyz:TSLA"},
                {"name": "ZOMBIE", "isDelisted": True},
            ],
            contexts=[
                {"openInterest": "10", "midPx": "60000", "impactPxs": ["59999", "60001"]},
                {"openInterest": "5", "midPx": "0.5", "impactPxs": ["0.49", "0.51"]},
                {"openInterest": "100", "midPx": "180", "impactPxs": ["179", "181"]},
                {"openInterest": "1", "midPx": "1", "impactPxs": ["1", "1"]},
            ],
        )
        src = _src_with_post(payload)

        records = await src.fetch_liquidity(_TS)

        assert {r.symbol for r in records} == {"BTCUSDT"}


# ============================================================ k-prefix renaming


class TestKPrefixNormalisation:
    """HL ``kPEPE`` -> CSV ``1000PEPEUSDT`` for cross-venue join with CEX."""

    @pytest.mark.parametrize(
        "hl_name,expected_csv_symbol",
        [
            # HL k-prefix memecoin perps -> CEX 1000-prefix
            ("kPEPE", "1000PEPEUSDT"),
            ("kBONK", "1000BONKUSDT"),
            ("kFLOKI", "1000FLOKIUSDT"),
            ("kSHIB", "1000SHIBUSDT"),
            ("kLUNC", "1000LUNCUSDT"),
            ("kDOGS", "1000DOGSUSDT"),
            ("kNEIRO", "1000NEIROUSDT"),
            # Standard tickers - no change
            ("BTC", "BTCUSDT"),
            ("ETH", "ETHUSDT"),
            ("HYPE", "HYPEUSDT"),
            # Already-suffixed names pass through unchanged (defensive)
            ("BTCUSDT", "BTCUSDT"),
            ("kPEPEUSDT", "kPEPEUSDT"),  # not in whitelist; defensive only
            # Non-whitelisted k-named tokens not remapped
            ("kASTRO", "kASTROUSDT"),
        ],
    )
    def test_normalize_perp_symbol(self, hl_name: str, expected_csv_symbol: str) -> None:
        assert _normalize_perp_symbol(hl_name) == expected_csv_symbol

    @pytest.mark.parametrize(
        "csv_symbol,expected_hl_coin",
        [
            ("1000PEPEUSDT", "kPEPE"),
            ("1000BONKUSDT", "kBONK"),
            ("1000FLOKIUSDT", "kFLOKI"),
            ("1000SHIBUSDT", "kSHIB"),
            ("1000LUNCUSDT", "kLUNC"),
            ("1000DOGSUSDT", "kDOGS"),
            ("1000NEIROUSDT", "kNEIRO"),
            # Standard tickers round-trip via plain strip
            ("BTCUSDT", "BTC"),
            ("ETHUSDT", "ETH"),
        ],
    )
    def testdenormalize_to_hl_coin(self, csv_symbol: str, expected_hl_coin: str) -> None:
        assert denormalize_to_hl_coin(csv_symbol) == expected_hl_coin

    @pytest.mark.asyncio
    async def test_funding_renames_kpepe_to_1000pepe(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "BTC"}, {"name": "kPEPE"}],
            contexts=[{"funding": "0.0001"}, {"funding": "0.0002"}],
        )
        src = _src_with_post(payload)

        records = await src.fetch_funding_rates(_TS)

        symbols = {r.symbol for r in records}
        assert symbols == {"BTCUSDT", "1000PEPEUSDT"}

    @pytest.mark.asyncio
    async def test_prices_rename_kbonk_to_1000bonk(self) -> None:
        src = _src_with_post({"BTC": "60000", "kBONK": "0.000045"})

        records = await src.fetch_prices(_TS)

        by_sym = {r.symbol: r for r in records}
        assert "BTCUSDT" in by_sym
        assert "1000BONKUSDT" in by_sym
        assert by_sym["1000BONKUSDT"].price == pytest.approx(0.000045)

    @pytest.mark.asyncio
    async def test_liquidity_renames_kshib_to_1000shib(self) -> None:
        payload = _meta_and_ctx(
            universe=[{"name": "kSHIB"}],
            contexts=[
                {
                    "openInterest": "1000000",
                    "midPx": "0.025",
                    "impactPxs": ["0.0249", "0.0251"],
                }
            ],
        )
        src = _src_with_post(payload)

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        assert records[0].symbol == "1000SHIBUSDT"

    @pytest.mark.asyncio
    async def test_orderbook_depth_uses_hl_coin_for_l2book_payload(self) -> None:
        """``fetch_orderbook_depth("1000PEPEUSDT", ...)`` must POST l2Book with ``coin="kPEPE"`` - HL
        only knows the k-prefix, never the 1000-prefix.
        """
        src = HyperliquidSource()
        post_mock = AsyncMock(
            return_value={
                "levels": [
                    [{"px": "0.0010", "sz": "1000"}],
                    [{"px": "0.0011", "sz": "1000"}],
                ]
            }
        )
        src._post = post_mock  # type: ignore[method-assign]

        rec = await src.fetch_orderbook_depth("1000PEPEUSDT", _TS)

        assert rec is not None
        assert rec.symbol == "1000PEPEUSDT"  # symbol kept from caller
        # Verify the actual payload sent to /info
        post_mock.assert_called_once()
        sent_payload = post_mock.call_args.args[0]
        assert sent_payload == {"type": "l2Book", "coin": "kPEPE"}


# ============================================================ book sockets


class TestBulkBooks:
    @pytest.mark.asyncio
    async def test_the_quote_is_the_touch_not_the_impact_price(self) -> None:
        src = _src_with_post(
            _meta_and_ctx(
                universe=[{"name": "ETH"}],
                contexts=[{"openInterest": "1000", "midPx": "100", "impactPxs": ["90", "110"]}],
            )
        )
        src.depth_range_pct = 5.0
        stub_hl_books(src, {"ETH": hl_book()})

        r = (await src.fetch_liquidity(_TS))[0]

        assert r.best_bid == 100.0
        assert r.best_ask == 101.0
        assert r.bid_ask_pct == pytest.approx(1 / 100.5 * 100)
        assert r.depth_usd == pytest.approx(100 * 2 + 101 * 2)

    @pytest.mark.asyncio
    async def test_a_dead_socket_falls_back_to_impact_prices(self) -> None:
        """Degraded, not absent - the venue still publishes rows."""
        src = _src_with_post(
            _meta_and_ctx(
                universe=[{"name": "ETH"}],
                contexts=[{"openInterest": "1000", "midPx": "100", "impactPxs": ["90", "110"]}],
            )
        )
        stub_hl_books(src, None)

        r = (await src.fetch_liquidity(_TS))[0]

        assert r.best_bid == 90.0
        assert r.depth_usd == 0.0

    @pytest.mark.asyncio
    async def test_a_coin_with_neither_book_nor_impact_quotes_nothing(self) -> None:
        src = _src_with_post(
            _meta_and_ctx(
                universe=[{"name": "ETH"}],
                contexts=[{"openInterest": "1000", "midPx": "100", "impactPxs": ["110", "90"]}],
            )
        )
        stub_hl_books(src, {})

        r = (await src.fetch_liquidity(_TS))[0]

        assert r.best_bid == 0.0
        assert r.bid_ask_pct == 0.0
