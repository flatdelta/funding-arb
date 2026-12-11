"""Tests for DydxSource (native non-CCXT DEX adapter)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_dex_source import create_dex_source
from data_daemon.infrastructure.exchanges.dydx_source import (
    DydxSource,
    _norm_symbol,
    _to_float,
)
from data_daemon.tests.conftest import dydx_book, stub_dydx_books


_TS = datetime(2025, 6, 1, tzinfo=UTC)


class _FakeResp:
    def __init__(self, payload: Any, raise_exc: Exception | None = None) -> None:
        self._payload = payload
        self._raise = raise_exc

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self) -> Any:
        if self._raise is not None:
            raise self._raise
        return self._payload


class _FakeSession:
    """Minimal aiohttp.ClientSession stand-in: .get() yields a fixed response."""

    def __init__(self, payload: Any = None, raise_exc: Exception | None = None) -> None:
        self._payload = payload
        self._raise = raise_exc
        self.closed = False

    def get(self, url: str) -> _FakeResp:
        return _FakeResp(self._payload, self._raise)

    async def close(self) -> None:
        self.closed = True


def _market(
    *,
    status: str = "ACTIVE",
    next_funding: str | None = "0.00000111458333333333",
    oracle: str | None = "73590.25",
    oi: str | None = "366.10",
) -> dict:
    m: dict[str, Any] = {"status": status}
    if next_funding is not None:
        m["nextFundingRate"] = next_funding
    if oracle is not None:
        m["oraclePrice"] = oracle
    if oi is not None:
        m["openInterest"] = oi
    return m


# ============================================================ helpers


class TestHelpers:
    def test_norm_symbol(self) -> None:
        assert _norm_symbol("BTC-USD") == "BTCUSDT"
        assert _norm_symbol("1INCH-USD") == "1INCHUSDT"

    def test_to_float(self) -> None:
        assert _to_float("1.5") == pytest.approx(1.5)
        assert _to_float(2) == pytest.approx(2.0)
        assert _to_float(None) is None
        assert _to_float("not-a-number") is None
        assert _to_float({}) is None  # TypeError path


# ============================================================ lifecycle


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_connect_then_close(self) -> None:
        src = DydxSource()
        await src.connect()
        assert src._session is not None
        await src.close()  # closes the real session

    @pytest.mark.asyncio
    async def test_close_without_connect_is_noop(self) -> None:
        src = DydxSource()
        await src.close()  # _session is None -> no-op
        assert src._session is None

    def test_exchange_name(self) -> None:
        assert DydxSource().exchange_name == "dydx"


# ============================================================ funding


class TestFundingRates:
    @pytest.mark.asyncio
    async def test_basic_record_hourly_to_8h(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(return_value={"BTC-USD": _market(next_funding="0.0001")})  # type: ignore[method-assign]

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.exchange == "dydx"
        assert r.symbol == "BTCUSDT"
        assert r.rate == pytest.approx(0.0001)
        assert r.rate_8h == pytest.approx(0.0008)
        assert r.interval_hours == 1
        assert r.predicted_rate is None

    @pytest.mark.asyncio
    async def test_skips_inactive_and_missing_rate(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "BTC-USD": _market(),
                "ETH-USD": _market(status="PAUSED"),  # not ACTIVE -> skip
                "SOL-USD": _market(next_funding=None),  # no rate -> skip
            }
        )

        records = await src.fetch_funding_rates(_TS)

        assert {r.symbol for r in records} == {"BTCUSDT"}


# ============================================================ prices


class TestPrices:
    @pytest.mark.asyncio
    async def test_price_record(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(return_value={"BTC-USD": _market(oracle="73590.25")})  # type: ignore[method-assign]

        records = await src.fetch_prices(_TS)

        assert len(records) == 1
        assert records[0].symbol == "BTCUSDT"
        assert records[0].price == pytest.approx(73590.25)

    @pytest.mark.asyncio
    async def test_skips_inactive_and_nonpositive_price(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "BTC-USD": _market(),
                "ETH-USD": _market(status="CANCEL_ONLY"),  # skip
                "SOL-USD": _market(oracle="0"),  # price 0 -> skip
                "XRP-USD": _market(oracle=None),  # price None -> skip
            }
        )

        records = await src.fetch_prices(_TS)

        assert {r.symbol for r in records} == {"BTCUSDT"}


# ============================================================ liquidity


class TestLiquidity:
    @pytest.mark.asyncio
    async def test_oi_usd_from_base_x_oracle(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={"BTC-USD": _market(oracle="70000", oi="2.5")}
        )
        stub_dydx_books(src, {})

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        rec = records[0]
        assert rec.symbol == "BTCUSDT"
        assert rec.oi_usd == pytest.approx(175_000)
        # No book for this market: quoting nothing beats quoting a zero spread,
        # which reads to the gate as a flawless book.
        assert rec.best_bid == 0.0
        assert rec.best_ask == 0.0
        assert rec.bid_ask_pct == 0.0

    @pytest.mark.asyncio
    async def test_zero_oi_when_price_missing_and_skips_inactive(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "BTC-USD": _market(oracle="0", oi="2.5"),  # price 0 -> oi_usd 0
                "ETH-USD": _market(status="FINAL_SETTLEMENT"),  # skip
            }
        )
        stub_dydx_books(src, {})

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        assert records[0].oi_usd == 0.0


# ============================================================ orderbook enrichment


class TestOrderbookDepth:
    @pytest.mark.asyncio
    async def test_returns_bid_ask_and_depth(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(  # type: ignore[assignment]
            payload={
                "bids": [{"price": "100", "size": "2"}, {"price": "99", "size": "5"}],
                "asks": [{"price": "101", "size": "3"}, {"price": "102", "size": "4"}],
            }
        )

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.exchange == "dydx"
        assert rec.symbol == "BTCUSDT"
        assert rec.best_bid == pytest.approx(100)
        assert rec.best_ask == pytest.approx(101)
        assert rec.bid_ask_pct == pytest.approx((101 - 100) / 100.5 * 100)
        assert rec.depth_usd > 0

    @pytest.mark.asyncio
    async def test_non_dict_body_returns_none(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(payload=["unexpected"])  # type: ignore[assignment]
        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_empty_book_is_measured_at_zero_depth(self) -> None:
        """CROUSDT's real shape: the venue answers, the book holds nothing."""
        src = DydxSource()
        src._session = _FakeSession(payload={"bids": [], "asks": []})  # type: ignore[assignment]

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)

    @pytest.mark.asyncio
    async def test_exception_propagates(self) -> None:
        # Genuine errors must propagate so the collector counts them via
        # ErrorCounters (was swallowed to None, hiding rate-limits).
        src = DydxSource()
        src._session = _FakeSession(raise_exc=ConnectionError("boom"))  # type: ignore[assignment]
        with pytest.raises(ConnectionError, match="boom"):
            await src.fetch_orderbook_depth("BTCUSDT", _TS)


# ============================================================ transport


class TestMarkets:
    @pytest.mark.asyncio
    async def test_parses_markets_map(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(payload={"markets": {"BTC-USD": _market()}})  # type: ignore[assignment]
        markets = await src._markets()
        assert "BTC-USD" in markets

    @pytest.mark.asyncio
    async def test_non_dict_body_returns_empty(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(payload=["nope"])  # type: ignore[assignment]
        assert await src._markets() == {}

    @pytest.mark.asyncio
    async def test_markets_not_a_dict_returns_empty(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(payload={"markets": "broken"})  # type: ignore[assignment]
        assert await src._markets() == {}


# ============================================================ registry


class TestRegistry:
    def test_create_dex_source_returns_dydx(self) -> None:
        src = create_dex_source("dydx")
        assert isinstance(src, DydxSource)


# ============================================================ book sockets


class TestBulkBooks:
    """dydx publishes no book in bulk anywhere - not in perpetualMarkets, not in the v4_markets channel
    - so quotes reached 42 of 114 markets until the sockets landed.
    """

    @pytest.mark.asyncio
    async def test_bulk_records_carry_quotes_and_depth(self) -> None:
        src = DydxSource()
        src.depth_range_pct = 5.0
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={"BTC-USD": _market(oracle="70000", oi="2.5")}
        )
        stub_dydx_books(src, {"BTC-USD": dydx_book()})

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.best_bid == 100.0
        assert rec.best_ask == 101.0
        assert rec.bid_ask_pct == pytest.approx(1 / 100.5 * 100)
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)
        assert rec.oi_usd == pytest.approx(175_000)

    @pytest.mark.asyncio
    async def test_a_dead_socket_leaves_oi_rows_standing(self) -> None:
        src = DydxSource()
        src._markets = AsyncMock(  # type: ignore[method-assign]
            return_value={"BTC-USD": _market(oracle="70000", oi="2.5")}
        )
        stub_dydx_books(src, None)

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.oi_usd == pytest.approx(175_000)
        assert rec.best_bid == 0.0
        assert rec.depth_usd == 0.0

    @pytest.mark.asyncio
    async def test_enrichment_prefers_the_cycle_snapshot_over_a_request(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(payload={"bids": [], "asks": []})  # type: ignore[assignment]
        stub_dydx_books(src, {"BTC-USD": dydx_book()})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)

    @pytest.mark.asyncio
    async def test_enrichment_falls_back_to_rest_for_a_market_the_sockets_missed(self) -> None:
        src = DydxSource()
        src._session = _FakeSession(  # type: ignore[assignment]
            payload={"bids": [{"price": "100", "size": "2"}], "asks": [{"price": "101", "size": "2"}]}
        )
        stub_dydx_books(src, {})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.best_bid == 100.0

    @pytest.mark.asyncio
    async def test_a_one_sided_cached_book_falls_through_to_a_measured_rest_read(self) -> None:
        """The cached branch still demands a two-sided touch to quote; past it, the REST read now
        records what the venue answered - here an empty book, measured at zero - instead of
        returning None and leaving the leg unmeasured.
        """
        src = DydxSource()
        src._session = _FakeSession(payload={"bids": [], "asks": []})  # type: ignore[assignment]
        stub_dydx_books(src, {"BTC-USD": ([], [{"price": "101", "size": "2"}])})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")
