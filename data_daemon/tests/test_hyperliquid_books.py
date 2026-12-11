"""Tests for the hyperliquid ``l2Book`` socket reader."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import hyperliquid_books
from data_daemon.infrastructure.exchanges.hyperliquid_books import HyperliquidBookStream


def _lvl(px: str, sz: str) -> dict:
    return {"px": px, "sz": sz, "n": 1}


def _book(bids: list[dict] | None = None, asks: list[dict] | None = None) -> tuple:
    return (
        [_lvl("100", "2")] if bids is None else bids,
        [_lvl("101", "1")] if asks is None else asks,
    )


class TestQuotes:
    def test_two_sided_book_quotes(self) -> None:
        assert HyperliquidBookStream.bid_ask(_book()) == (100.0, 101.0)

    @pytest.mark.parametrize(
        "book",
        [
            ([], [_lvl("101", "1")]),
            ([_lvl("100", "2")], []),
            ([_lvl("102", "2")], [_lvl("101", "1")]),  # crossed
            ([{"sz": "2"}], [_lvl("101", "1")]),  # level without a price
        ],
        ids=["no-bid", "no-ask", "crossed", "priceless-level"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert HyperliquidBookStream.bid_ask(book) == (0.0, 0.0)


class TestDepth:
    def test_sums_both_sides_in_usd(self) -> None:
        book = ([_lvl("99", "2"), _lvl("98", "3")], [_lvl("101", "1"), _lvl("102", "4")])

        assert HyperliquidBookStream.depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_stops_at_the_band_edge(self) -> None:
        book = ([_lvl("100", "1"), _lvl("50", "100")], [_lvl("102", "1"), _lvl("200", "100")])

        assert HyperliquidBookStream.depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert HyperliquidBookStream.depth_usd(([], [_lvl("101", "1")]), 1.0) == 0.0

    def test_malformed_levels_are_skipped_not_counted(self) -> None:
        book = (
            [_lvl("99", "2"), ["98", "5"], {"px": None, "sz": "5"}, {"px": "98", "sz": "x"}],
            [_lvl("101", "1")],
        )

        assert HyperliquidBookStream.depth_usd(book, 5.0) == pytest.approx(99 * 2 + 101)


# transport


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    """Answers each subscribe with that coin's book, unless it is quiet."""

    def __init__(self, quiet: set[str], frames: list[_FakeMsg] | None) -> None:
        self._quiet = quiet
        self._scripted = frames is not None
        self.subscribed: list[str] = []
        self._queue: asyncio.Queue[_FakeMsg] = asyncio.Queue()
        for frame in frames or []:
            self._queue.put_nowait(frame)

    async def send_json(self, payload: dict) -> None:
        coin = payload["subscription"]["coin"]
        self.subscribed.append(coin)
        if not self._scripted and coin not in self._quiet:
            self._queue.put_nowait(
                _FakeMsg(
                    {
                        "channel": "l2Book",
                        "data": {"coin": coin, "time": 1, "levels": list(_book())},
                    }
                )
            )

    async def receive(self) -> _FakeMsg:
        return await self._queue.get()

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, quiet: set[str] | None, frames: list[_FakeMsg] | None) -> None:
        self._quiet = quiet or set()
        self._frames = frames
        self.connections: list[_FakeWs] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        ws = _FakeWs(self._quiet, self._frames)
        self.connections.append(ws)
        return ws


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hyperliquid_books, "_SUBSCRIBE_PACE_SEC", 0.0)
    monkeypatch.setattr(hyperliquid_books, "_DRAIN_SEC", 0.15)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    quiet: set[str] | None = None,
    frames: list[_FakeMsg] | None = None,
) -> _FakeSession:
    session = _FakeSession(quiet, frames)
    monkeypatch.setattr(hyperliquid_books.aiohttp, "ClientSession", lambda: session)
    return session


class TestRead:
    @pytest.mark.asyncio
    async def test_the_whole_universe_rides_one_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """177 subscriptions against a ceiling of 1000, on one of the ten connections this venue allows
        per IP.
        """
        session = _wire(monkeypatch)
        coins = [f"C{i}" for i in range(177)]

        books = await HyperliquidBookStream().snapshot(coins)

        assert len(books) == 177
        assert len(session.connections) == 1
        assert session.connections[0].subscribed == coins

    @pytest.mark.asyncio
    async def test_a_subscription_names_the_coin_and_the_book(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        books = await HyperliquidBookStream().snapshot(["BTC"])

        assert session.connections[0].subscribed == ["BTC"]
        assert HyperliquidBookStream.bid_ask(books["BTC"]) == (100.0, 101.0)

    @pytest.mark.asyncio
    async def test_a_coin_that_never_answers_is_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, quiet={"ETH"})

        assert sorted(await HyperliquidBookStream().snapshot(["BTC", "ETH"])) == ["BTC"]

    @pytest.mark.asyncio
    async def test_first_frame_per_coin_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            frames=[
                _FakeMsg({"channel": "l2Book", "data": {"coin": "BTC", "levels": list(_book())}}),
                _FakeMsg(
                    {
                        "channel": "l2Book",
                        "data": {
                            "coin": "BTC",
                            "levels": [[_lvl("999", "1")], [_lvl("1000", "1")]],
                        },
                    }
                ),
            ],
        )

        books = await HyperliquidBookStream().snapshot(["BTC"])

        assert HyperliquidBookStream.bid_ask(books["BTC"])[0] == 100.0

    @pytest.mark.asyncio
    async def test_frames_that_are_not_books_are_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            frames=[
                _FakeMsg({"channel": "subscriptionResponse"}),
                _FakeMsg({"channel": "l2Book", "data": {"coin": "BTC", "levels": [[]]}}),
                _FakeMsg({"channel": "l2Book", "data": {"levels": [[], []]}}),
            ],
        )

        assert await HyperliquidBookStream().snapshot(["BTC"]) == {}

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence must not read as a venue whose coins have no books."""
        _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await HyperliquidBookStream().snapshot(["BTC"])

    @pytest.mark.asyncio
    async def test_a_read_that_dies_stops_the_subscribe_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No point sending 176 more subscribes down a socket that is gone."""
        session = _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError):
            await HyperliquidBookStream().snapshot([f"C{i}" for i in range(177)])

        assert len(session.connections[0].subscribed) < 177

    @pytest.mark.asyncio
    async def test_no_coins_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        assert await HyperliquidBookStream().snapshot([]) == {}
        assert session.connections == []


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = HyperliquidBookStream()

        first = await stream.snapshot(["BTC"])
        second = await stream.snapshot(["BTC"])

        assert first == second
        assert len(session.connections) == 1

    @pytest.mark.asyncio
    async def test_cached_never_opens_a_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = HyperliquidBookStream()

        assert stream.cached() == {}
        await stream.snapshot(["BTC"])
        assert len(stream.cached()) == 1
        assert len(session.connections) == 1
