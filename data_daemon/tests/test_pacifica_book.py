"""Tests for the pacifica ``book`` socket reader."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import pacifica_book
from data_daemon.infrastructure.exchanges.pacifica_book import PacificaBookStream


def _lvl(price: str, amount: str) -> dict:
    return {"p": price, "a": amount, "n": 1}


def _book(bids: list[dict] | None = None, asks: list[dict] | None = None) -> tuple:
    return (
        [_lvl("100.0", "2")] if bids is None else bids,
        [_lvl("100.5", "1")] if asks is None else asks,
    )


class TestQuotes:
    def test_two_sided_book_quotes(self) -> None:
        assert PacificaBookStream.bid_ask(_book()) == (100.0, 100.5)

    @pytest.mark.parametrize(
        "book",
        [
            ([], [_lvl("100.5", "1")]),
            ([_lvl("100.0", "2")], []),
            ([_lvl("101.0", "2")], [_lvl("100.5", "1")]),  # crossed
            ([{"a": "2"}], [_lvl("100.5", "1")]),  # level without a price
        ],
        ids=["no-bid", "no-ask", "crossed", "priceless-level"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert PacificaBookStream.bid_ask(book) == (0.0, 0.0)


class TestDepth:
    def test_sums_both_sides_in_usd(self) -> None:
        book = (
            [_lvl("99", "2"), _lvl("98", "3")],
            [_lvl("101", "1"), _lvl("102", "4")],
        )

        # 99*2 + 98*3 + 101*1 + 102*4
        assert PacificaBookStream.depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_stops_at_the_band_edge(self) -> None:
        book = (
            [_lvl("100", "1"), _lvl("50", "100")],
            [_lvl("102", "1"), _lvl("200", "100")],
        )

        assert PacificaBookStream.depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert PacificaBookStream.depth_usd(([], [_lvl("100.5", "1")]), 1.0) == 0.0

    def test_malformed_levels_are_skipped_not_counted(self) -> None:
        book = (
            [_lvl("99", "2"), ["98", "5"], {"p": None, "a": "5"}, {"p": "98", "a": "x"}],
            [_lvl("101", "1")],
        )

        assert PacificaBookStream.depth_usd(book, 5.0) == pytest.approx(99 * 2 + 101)


# transport


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type: object = None) -> Any:
        return self._payload


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    def __init__(self, frames: list[_FakeMsg]) -> None:
        self._frames = list(frames)
        self.subscribed: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.subscribed.append(payload)

    async def receive(self) -> _FakeMsg:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.sleep(3600)  # quiet socket; the drain deadline ends the read
        raise AssertionError("unreachable")

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, symbols: Any, frames: list[_FakeMsg]) -> None:
        self._symbols = symbols
        self.ws = _FakeWs(frames)

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str) -> _FakeResp:
        return _FakeResp(self._symbols)

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        return self.ws


def _frame(symbol: str, bids: list[dict] | None = None, asks: list[dict] | None = None) -> _FakeMsg:
    book = _book(bids, asks)
    return _FakeMsg({"channel": "book", "data": {"s": symbol, "l": [book[0], book[1]]}})


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pacifica_book, "_SUBSCRIBE_PACE_SEC", 0.0)
    monkeypatch.setattr(pacifica_book, "_DRAIN_SEC", 0.15)


def _wire(monkeypatch: pytest.MonkeyPatch, symbols: Any, frames: list[_FakeMsg]) -> _FakeSession:
    session = _FakeSession(symbols, frames)
    monkeypatch.setattr(pacifica_book.aiohttp, "ClientSession", lambda: session)
    return session


_TWO = {"data": [{"symbol": "BTC"}, {"symbol": "ETH"}]}


class TestRead:
    @pytest.mark.asyncio
    async def test_subscribes_per_market_and_keys_canonically(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, _TWO, [_frame("BTC"), _frame("ETH")])

        books = await PacificaBookStream().snapshot()

        assert sorted(books) == ["BTCUSDT", "ETHUSDT"]
        assert [s["params"]["symbol"] for s in session.ws.subscribed] == ["BTC", "ETH"]
        assert {s["params"]["source"] for s in session.ws.subscribed} == {"book"}

    @pytest.mark.asyncio
    async def test_a_market_that_never_pushes_costs_only_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Waiting for the whole universe would hold the collection cycle."""
        _wire(monkeypatch, _TWO, [_frame("BTC")])

        assert sorted(await PacificaBookStream().snapshot()) == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_first_frame_per_market_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            {"data": [{"symbol": "BTC"}]},
            [_frame("BTC", bids=[_lvl("100", "1")]), _frame("BTC", bids=[_lvl("999", "1")])],
        )

        books = await PacificaBookStream().snapshot()

        assert PacificaBookStream.bid_ask(books["BTCUSDT"])[0] == 100.0

    @pytest.mark.asyncio
    async def test_frames_from_other_channels_are_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            {"data": [{"symbol": "BTC"}]},
            [
                _FakeMsg({"channel": "trades", "data": {"s": "BTC"}}),
                _FakeMsg({"channel": "book", "data": {"s": "BTC", "l": [[]]}}),  # one side
                _FakeMsg({"channel": "book", "data": {"l": [[], []]}}),  # no symbol
                _frame("BTC"),
            ],
        )

        assert sorted(await PacificaBookStream().snapshot()) == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence must not read as a venue with no markets."""
        _wire(monkeypatch, _TWO, [_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await PacificaBookStream().snapshot()

    @pytest.mark.asyncio
    async def test_no_markets_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {"data": []}, [])

        assert await PacificaBookStream().snapshot() == {}
        assert session.ws.subscribed == []

    @pytest.mark.asyncio
    async def test_a_malformed_market_list_is_survivable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, ["not", "a", "dict"], [])

        assert await PacificaBookStream().snapshot() == {}


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The bulk pass and enrichment both ask; only one socket opens."""
        session = _wire(monkeypatch, {"data": [{"symbol": "BTC"}]}, [_frame("BTC")])
        stream = PacificaBookStream()

        first = await stream.snapshot()
        second = await stream.snapshot()

        assert first == second
        assert len(session.ws.subscribed) == 1
