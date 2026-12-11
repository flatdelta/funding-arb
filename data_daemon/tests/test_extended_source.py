"""Tests for ExtendedSource (X10 native non-CCXT DEX adapter)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_dex_source import create_dex_source
from data_daemon.infrastructure.exchanges.extended_source import (
    ExtendedSource,
    _norm_symbol,
    _to_float,
)


_TS = datetime(2025, 6, 1, tzinfo=UTC)


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self) -> Any:
        return self._payload


class _FakeSession:
    def __init__(self, payload: Any = None, orderbook: Any = None) -> None:
        self._payload = payload
        self._orderbook = orderbook
        self.closed = False
        self.urls: list[str] = []

    def get(self, url: str) -> _FakeResp:
        self.urls.append(url)
        if url.endswith("/orderbook"):
            return _FakeResp(self._orderbook)
        return _FakeResp(self._payload)

    async def close(self) -> None:
        self.closed = True


def _stats(
    *,
    funding: str | None = "0.000013",
    mark: str | None = "70000",
    index: str | None = "69993",
    last: str | None = "70010",
    oi_usd: str | None = "93000000",
    bid: str | None = "69999",
    ask: str | None = "70001",
) -> dict:
    pairs = (
        ("fundingRate", funding),
        ("markPrice", mark),
        ("indexPrice", index),
        ("lastPrice", last),
        ("openInterest", oi_usd),
        ("bidPrice", bid),
        ("askPrice", ask),
    )
    return {k: v for k, v in pairs if v is not None}


# ============================================================ helpers


class TestHelpers:
    def test_norm_symbol(self) -> None:
        assert _norm_symbol("BTC-USD") == "BTCUSDT"
        assert _norm_symbol("ENA-USD") == "ENAUSDT"

    def test_to_float(self) -> None:
        assert _to_float("1.5") == pytest.approx(1.5)
        assert _to_float(2) == pytest.approx(2.0)
        assert _to_float(None) is None
        assert _to_float("x") is None
        assert _to_float([]) is None


# ============================================================ lifecycle


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_connect_then_close(self) -> None:
        src = ExtendedSource()
        await src.connect()
        assert src._session is not None
        await src.close()

    @pytest.mark.asyncio
    async def test_close_without_connect_is_noop(self) -> None:
        src = ExtendedSource()
        await src.close()
        assert src._session is None

    def test_exchange_name(self) -> None:
        assert ExtendedSource().exchange_name == "extended"


# ============================================================ funding


class TestFundingRates:
    @pytest.mark.asyncio
    async def test_hourly_to_8h_predicted_none(self) -> None:
        src = ExtendedSource()
        src._perp_stats = AsyncMock(return_value=[("BTC-USD", _stats(funding="0.0001", mark="100", index="99"))])  # type: ignore[method-assign]

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        r = records[0]
        assert r.exchange == "extended"
        assert r.symbol == "BTCUSDT"
        assert r.rate == pytest.approx(0.0001)
        assert r.rate_8h == pytest.approx(0.0008)
        assert r.interval_hours == 1
        # mark/index premium is not a forecast -> predicted_rate is always None
        assert r.predicted_rate is None

    @pytest.mark.asyncio
    async def test_skips_missing_rate_and_predicted_none(self) -> None:
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ("BTC-USD", _stats(funding=None)),  # no rate -> skip
                ("ETH-USD", _stats(funding="0.0002", mark=None, index=None)),  # predicted None
            ]
        )

        records = await src.fetch_funding_rates(_TS)

        assert len(records) == 1
        assert records[0].symbol == "ETHUSDT"
        assert records[0].predicted_rate is None


# ============================================================ prices


class TestPrices:
    @pytest.mark.asyncio
    async def test_uses_mark_then_falls_back_to_last(self) -> None:
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ("BTC-USD", _stats(mark="70000")),
                ("ETH-USD", _stats(mark=None, last="3500")),  # fallback to last
                ("SOL-USD", _stats(mark="0", last=None)),  # both unusable -> skip
            ]
        )

        records = await src.fetch_prices(_TS)

        prices = {r.symbol: r.price for r in records}
        assert prices["BTCUSDT"] == pytest.approx(70000)
        assert prices["ETHUSDT"] == pytest.approx(3500)
        assert "SOLUSDT" not in prices


# ============================================================ liquidity


def _levels_book(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> dict:
    """The venue's book shape: objects with price and qty, per side."""
    return {
        "bid": [{"price": p, "qty": q} for p, q in bids],
        "ask": [{"price": p, "qty": q} for p, q in asks],
    }


class TestLiquidity:
    @pytest.mark.asyncio
    async def test_record_comes_from_the_book_not_the_bulk_quote(self) -> None:
        src = ExtendedSource()
        src.depth_range_pct = 100.0  # whole book inside the band
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[("BTC-USD", _stats(oi_usd="1000000", bid="1", ask="999"))]
        )
        src._orderbook = AsyncMock(  # type: ignore[method-assign]
            return_value=_levels_book(bids=[("100", "2")], asks=[("102", "3")])
        )

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        rec = records[0]
        assert rec.oi_usd == pytest.approx(1_000_000)  # still from bulk
        assert rec.best_bid == pytest.approx(100)  # from the book, not "1"
        assert rec.best_ask == pytest.approx(102)  # from the book, not "999"
        assert rec.bid_ask_pct == pytest.approx((102 - 100) / 101 * 100)
        assert rec.depth_usd == pytest.approx(100 * 2 + 102 * 3)
        assert rec.depth_basis == "book"

    @pytest.mark.asyncio
    async def test_an_empty_book_publishes_a_measured_zero_not_the_bulk_quote(self) -> None:
        # The venue's real shape: the median market answers 62 bytes with no
        # bids and no asks at all.
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[("ARC-USD", _stats(oi_usd="500", bid="0.05", ask="0.0501"))]
        )
        src._orderbook = AsyncMock(return_value=_levels_book(bids=[], asks=[]))  # type: ignore[method-assign]

        (rec,) = await src.fetch_liquidity(_TS)

        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)
        assert rec.oi_usd == pytest.approx(500)
        assert (rec.best_bid, rec.best_ask) == (0.0, 0.0)

    @pytest.mark.asyncio
    async def test_a_one_sided_book_publishes_measured_zero_depth(self) -> None:
        # ARC held three levels and no asks when dry-run opened it at a -5.36%
        # basis.
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[("ARC-USD", _stats(oi_usd="500"))]
        )
        src._orderbook = AsyncMock(  # type: ignore[method-assign]
            return_value=_levels_book(bids=[("0.05", "10")], asks=[])
        )

        (rec,) = await src.fetch_liquidity(_TS)

        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)
        assert (rec.best_bid, rec.best_ask) == (0.05, 0.0)

    @pytest.mark.asyncio
    async def test_a_crossed_book_publishes_measured_zero_with_no_trusted_touch(self) -> None:
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[("ARC-USD", _stats(oi_usd="500"))]
        )
        src._orderbook = AsyncMock(  # type: ignore[method-assign]
            return_value=_levels_book(bids=[("0.06", "1")], asks=[("0.05", "1")])
        )

        (rec,) = await src.fetch_liquidity(_TS)

        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")
        assert (rec.best_bid, rec.best_ask) == (0.0, 0.0)

    @pytest.mark.asyncio
    async def test_a_market_whose_book_read_fails_is_absent_not_zero(self) -> None:
        # A transient failure must not publish a row: absence is unmeasured,
        # and the gate refuses what it cannot measure.
        src = ExtendedSource()
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            return_value=[("BTC-USD", _stats()), ("ETH-USD", _stats())]
        )
        src._orderbook = AsyncMock(  # type: ignore[method-assign]
            side_effect=[RuntimeError("boom"), _levels_book(bids=[("100", "1")], asks=[("101", "1")])]
        )

        records = await src.fetch_liquidity(_TS)

        assert [r.symbol for r in records] == ["ETHUSDT"]


# ============================================================ transport


class TestPerpStats:
    @pytest.mark.asyncio
    async def test_filters_to_active_perpetual(self) -> None:
        src = ExtendedSource()
        src._session = _FakeSession(  # type: ignore[assignment]
            payload={
                "status": "OK",
                "data": [
                    {"name": "BTC-USD", "type": "PERPETUAL", "status": "ACTIVE", "marketStats": _stats()},
                    {"name": "ETH-USD", "type": "SPOT", "status": "ACTIVE", "marketStats": _stats()},  # spot -> skip
                    {"name": "SOL-USD", "type": "PERPETUAL", "status": "PAUSED", "marketStats": _stats()},  # skip
                    {
                        "name": "XRP-USD",
                        "type": "PERPETUAL",
                        "status": "ACTIVE",
                        "marketStats": None,
                    },  # bad stats -> skip
                    {
                        "name": None,
                        "type": "PERPETUAL",
                        "status": "ACTIVE",
                        "marketStats": _stats(),
                    },  # bad name -> skip
                ],
            }
        )

        out = await src._perp_stats()

        assert [name for name, _ in out] == ["BTC-USD"]

    @pytest.mark.asyncio
    async def test_non_dict_body_returns_empty(self) -> None:
        src = ExtendedSource()
        src._session = _FakeSession(payload=["nope"])  # type: ignore[assignment]
        assert await src._perp_stats() == []

    @pytest.mark.asyncio
    async def test_missing_data_key_returns_empty(self) -> None:
        src = ExtendedSource()
        src._session = _FakeSession(payload={"status": "OK"})  # type: ignore[assignment]
        assert await src._perp_stats() == []


# ============================================================ registry


class TestRegistry:
    def test_create_dex_source_returns_extended(self) -> None:
        assert isinstance(create_dex_source("extended"), ExtendedSource)


# ============================================================ depth


def _book(bid: Any, ask: Any) -> dict:
    return {"status": "OK", "data": {"market": "BTC-USD", "bid": bid, "ask": ask}}


class TestOrderbookDepth:
    """Depth is the only liquidity fact bulk cannot supply, and on this venue it is the one that
    decides tradability - the bulk quote is echoed mark on exactly the thin markets where the book
    is empty.
    """

    @staticmethod
    def _src(orderbook: Any) -> ExtendedSource:
        src = ExtendedSource()
        src._session = _FakeSession(orderbook=orderbook)  # type: ignore[assignment]
        src._market_names = {"BTCUSDT": "BTC-USD"}
        return src

    @pytest.mark.asyncio
    async def test_sums_both_sides_within_the_band(self) -> None:
        src = self._src(
            _book(
                bid=[{"price": "99", "qty": "2"}, {"price": "98", "qty": "3"}],
                ask=[{"price": "101", "qty": "1"}, {"price": "102", "qty": "4"}],
            )
        )

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        # 99*2 + 98*3 + 101*1 + 102*4 = 198 + 294 + 101 + 408
        assert rec.depth_usd == pytest.approx(1001.0)
        assert rec.best_bid == 99.0
        assert rec.best_ask == 101.0
        assert rec.bid_ask_pct == pytest.approx(2.0)

    @pytest.mark.asyncio
    async def test_stops_at_the_band_edge(self) -> None:
        src = self._src(
            _book(
                bid=[{"price": "100", "qty": "1"}, {"price": "50", "qty": "100"}],
                ask=[{"price": "102", "qty": "1"}, {"price": "200", "qty": "100"}],
            )
        )

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=1.0)

        assert rec is not None
        # Only the touch on each side falls inside +/-1% of a mid of 101.
        assert rec.depth_usd == pytest.approx(202.0)

    @pytest.mark.asyncio
    async def test_a_book_with_no_bids_is_reported_as_measured_zero(self) -> None:
        src = self._src(_book(bid=None, ask=[{"price": "0.05", "qty": "1200"}]))
        src._market_names = {"ARCUSDT": "ARC-USD"}

        rec = await src.fetch_orderbook_depth("ARCUSDT", _TS)

        # Measured at zero depth - the refusal now happens at the gate, on a
        # number, instead of via a missing row.
        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)
        assert "/info/markets/ARC-USD/orderbook" in src._session.urls[-1]  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_malformed_levels_are_skipped_not_counted(self) -> None:
        """A level that is not a dict, or carries no usable price or size, contributes nothing rather
        than crashing the enrichment pass.
        """
        src = self._src(
            _book(
                bid=[
                    {"price": "99", "qty": "2"},
                    ["98", "5"],
                    {"price": None, "qty": "5"},
                    {"price": "98", "qty": "x"},
                ],
                ask=[{"price": "101", "qty": "1"}],
            )
        )

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx(99 * 2 + 101 * 1)

    @pytest.mark.asyncio
    async def test_an_unknown_symbol_costs_no_request(self) -> None:
        src = self._src(_book(bid=[], ask=[]))

        assert await src.fetch_orderbook_depth("NOPEUSDT", _TS) is None
        assert src._session.urls == []  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_market_name_is_learned_from_bulk_when_cold(self) -> None:
        src = self._src(_book(bid=[{"price": "1", "qty": "1"}], ask=[{"price": "2", "qty": "1"}]))
        src._market_names = {}
        src._perp_stats = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda: setattr(src, "_market_names", {"BTCUSDT": "BTC-USD"})
        )

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert "/info/markets/BTC-USD/orderbook" in src._session.urls[-1]  # type: ignore[union-attr]


class TestSweepPacing:
    """The sweep's rate must come from the venue's tolerance, not from its response time."""

    @pytest.mark.asyncio
    async def test_reads_overlap_instead_of_waiting_on_each_other(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        import data_daemon.infrastructure.exchanges.extended_source as mod

        # Take the rate limiter out of the way; this test is about whether slow
        # reads overlap at all.
        monkeypatch.setattr(mod, "_BOOK_RATE_PER_SEC", 10_000.0)
        latency = 0.05
        markets = [f"M{i}-USD" for i in range(12)]

        async def slow_book(market: str) -> dict:
            await asyncio.sleep(latency)
            return _levels_book(bids=[("1", "1")], asks=[("2", "1")])

        src = ExtendedSource()
        src._orderbook = slow_book  # type: ignore[method-assign]

        loop = asyncio.get_running_loop()
        started = loop.time()
        books = await src._sweep_books(markets)
        elapsed = loop.time() - started

        assert set(books) == set(markets)
        # Serial would cost 12 x 0.05 = 0.6s.
        assert elapsed < len(markets) * latency / 3

    @pytest.mark.asyncio
    async def test_it_holds_the_aggregate_rate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        import data_daemon.infrastructure.exchanges.extended_source as mod

        rate = 40.0
        monkeypatch.setattr(mod, "_BOOK_RATE_PER_SEC", rate)
        markets = [f"M{i}-USD" for i in range(10)]

        async def instant_book(market: str) -> dict:
            return _levels_book(bids=[("1", "1")], asks=[("2", "1")])

        src = ExtendedSource()
        src._orderbook = instant_book  # type: ignore[method-assign]

        loop = asyncio.get_running_loop()
        started = loop.time()
        await src._sweep_books(markets)
        elapsed = loop.time() - started

        # Ten sends at 40/s occupy nine intervals; instant replies must not let
        # them all go at once.
        assert elapsed >= (len(markets) - 1) / rate

    @pytest.mark.asyncio
    async def test_it_caps_how_many_reads_are_in_flight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        import data_daemon.infrastructure.exchanges.extended_source as mod

        monkeypatch.setattr(mod, "_BOOK_RATE_PER_SEC", 10_000.0)
        monkeypatch.setattr(mod, "_BOOK_CONCURRENCY", 4)
        in_flight = 0
        peak = 0

        async def tracked_book(market: str) -> dict:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.01)
                return _levels_book(bids=[("1", "1")], asks=[("2", "1")])
            finally:
                in_flight -= 1

        src = ExtendedSource()
        src._orderbook = tracked_book  # type: ignore[method-assign]

        await src._sweep_books([f"M{i}-USD" for i in range(20)])

        assert peak <= 4

    @pytest.mark.asyncio
    async def test_one_failed_read_does_not_lose_the_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import data_daemon.infrastructure.exchanges.extended_source as mod

        monkeypatch.setattr(mod, "_BOOK_RATE_PER_SEC", 10_000.0)

        async def flaky_book(market: str) -> dict | None:
            if market == "BOOM-USD":
                raise TimeoutError("hung read")
            if market == "NONE-USD":
                return None
            return _levels_book(bids=[("1", "1")], asks=[("2", "1")])

        src = ExtendedSource()
        src._orderbook = flaky_book  # type: ignore[method-assign]

        books = await src._sweep_books(["OK-USD", "BOOM-USD", "NONE-USD"])

        assert set(books) == {"OK-USD"}
