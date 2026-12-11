"""Tests for the dydx ``v4_orderbook`` socket reader."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import dydx_books
from data_daemon.infrastructure.exchanges.dydx_books import DydxBookStream


def _lvl(price: str, size: str) -> dict:
    return {"price": price, "size": size}


def _book(bids: list[dict] | None = None, asks: list[dict] | None = None) -> tuple:
    return (
        [_lvl("100", "2")] if bids is None else bids,
        [_lvl("101", "1")] if asks is None else asks,
    )


class TestQuotes:
    def test_two_sided_book_quotes(self) -> None:
        assert DydxBookStream.bid_ask(_book()) == (100.0, 101.0)

    @pytest.mark.parametrize(
        "book",
        [
            ([], [_lvl("101", "1")]),
            ([_lvl("100", "2")], []),
            ([_lvl("102", "2")], [_lvl("101", "1")]),  # crossed
            ([{"size": "2"}], [_lvl("101", "1")]),  # level without a price
        ],
        ids=["no-bid", "no-ask", "crossed", "priceless-level"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert DydxBookStream.bid_ask(book) == (0.0, 0.0)


class TestDepth:
    def test_sums_both_sides_in_usd(self) -> None:
        book = ([_lvl("99", "2"), _lvl("98", "3")], [_lvl("101", "1"), _lvl("102", "4")])

        assert DydxBookStream.depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_stops_at_the_band_edge(self) -> None:
        """A wide spread can leave no level inside the band at all, which is how 33 of 114 markets read
        zero depth while quoting fine.
        """
        book = ([_lvl("100", "1"), _lvl("50", "100")], [_lvl("102", "1"), _lvl("200", "100")])

        assert DydxBookStream.depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert DydxBookStream.depth_usd(([], [_lvl("101", "1")]), 1.0) == 0.0

    def test_malformed_levels_are_skipped_not_counted(self) -> None:
        book = (
            [_lvl("99", "2"), ["98", "5"], {"price": None, "size": "5"}, {"price": "98", "size": "x"}],
            [_lvl("101", "1")],
        )

        assert DydxBookStream.depth_usd(book, 5.0) == pytest.approx(99 * 2 + 101)


# transport


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    """Answers each subscribe with a snapshot, up to a ceiling."""

    def __init__(self, ceiling: int, frames: list[_FakeMsg] | None = None) -> None:
        self._ceiling = ceiling
        self.subscribed: list[str] = []
        self._queue: asyncio.Queue[_FakeMsg] = asyncio.Queue()
        for frame in frames or []:
            self._queue.put_nowait(frame)

    async def send_json(self, payload: dict) -> None:
        ticker = payload["id"]
        self.subscribed.append(ticker)
        if len(self.subscribed) <= self._ceiling:
            self._queue.put_nowait(
                _FakeMsg(
                    {
                        "type": "subscribed",
                        "channel": "v4_orderbook",
                        "id": ticker,
                        "contents": {"bids": _book()[0], "asks": _book()[1]},
                    }
                )
            )

    async def receive(self) -> _FakeMsg:
        # Over the ceiling nothing is ever queued: no answer, no error.
        return await self._queue.get()

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, ceiling: int, frames: list[_FakeMsg] | None = None) -> None:
        self._ceiling = ceiling
        self._frames = frames
        self.connections: list[_FakeWs] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        ws = _FakeWs(self._ceiling, self._frames)
        self.connections.append(ws)
        return ws


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dydx_books, "_SUBSCRIBE_PACE_SEC", 0.0)
    monkeypatch.setattr(dydx_books, "_DRAIN_SEC", 0.15)


def _wire(monkeypatch: pytest.MonkeyPatch, ceiling: int = 32, frames: list[_FakeMsg] | None = None) -> _FakeSession:
    session = _FakeSession(ceiling, frames)
    monkeypatch.setattr(dydx_books.aiohttp, "ClientSession", lambda: session)
    return session


def _tickers(n: int) -> list[str]:
    return [f"T{i}-USD" for i in range(n)]


class TestChunking:
    @pytest.mark.asyncio
    async def test_a_universe_is_split_across_connections(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """114 markets against a ceiling of 32 is four sockets."""
        session = _wire(monkeypatch)

        books = await DydxBookStream().snapshot(_tickers(114))

        assert len(books) == 114
        assert len(session.connections) == 4
        assert [len(c.subscribed) for c in session.connections] == [32, 32, 32, 18]

    @pytest.mark.asyncio
    async def test_no_connection_is_given_more_than_the_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Over the ceiling the venue answers nothing and reports nothing, so exceeding it would look
        like markets without books.
        """
        session = _wire(monkeypatch)

        await DydxBookStream().snapshot(_tickers(33))

        assert max(len(c.subscribed) for c in session.connections) <= 32

    @pytest.mark.asyncio
    async def test_a_short_universe_uses_one_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        assert len(await DydxBookStream().snapshot(_tickers(5))) == 5
        assert len(session.connections) == 1

    @pytest.mark.asyncio
    async def test_no_markets_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        assert await DydxBookStream().snapshot([]) == {}
        assert session.connections == []

    @pytest.mark.asyncio
    async def test_a_venue_that_answers_short_still_returns_what_came(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, ceiling=3)

        assert len(await DydxBookStream().snapshot(_tickers(10))) == 3


class TestRead:
    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence must not read as markets with no books."""
        _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await DydxBookStream().snapshot(_tickers(2))

    @pytest.mark.asyncio
    async def test_an_error_frame_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, frames=[_FakeMsg({"type": "error", "message": "bad id"})])

        with pytest.raises(RuntimeError, match="bad id"):
            await DydxBookStream().snapshot(_tickers(2))

    @pytest.mark.asyncio
    async def test_a_read_that_dies_stops_the_subscribe_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No point sending 31 more subscribes down a socket that is gone."""
        session = _wire(monkeypatch, ceiling=0, frames=[_FakeMsg({"type": "error", "message": "x"})])

        with pytest.raises(RuntimeError):
            await DydxBookStream().snapshot(_tickers(32))

        assert len(session.connections[0].subscribed) < 32

    @pytest.mark.asyncio
    async def test_frames_that_are_not_snapshots_are_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            ceiling=0,  # only the scripted frames reach the reader
            frames=[
                _FakeMsg({"type": "connected"}),
                _FakeMsg({"channel": "v4_trades", "type": "subscribed", "id": "T0-USD"}),
                _FakeMsg({"channel": "v4_orderbook", "type": "channel_data", "id": "T0-USD"}),
                _FakeMsg({"channel": "v4_orderbook", "type": "subscribed", "contents": {}}),
            ],
        )

        assert await DydxBookStream().snapshot(_tickers(1)) == {}


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = DydxBookStream()

        first = await stream.snapshot(_tickers(2))
        second = await stream.snapshot(_tickers(2))

        assert first == second
        assert len(session.connections) == 1

    @pytest.mark.asyncio
    async def test_cached_never_opens_a_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Enrichment asks per symbol; re-reading would cost four sockets."""
        session = _wire(monkeypatch)
        stream = DydxBookStream()

        assert stream.cached() == {}
        await stream.snapshot(_tickers(2))
        assert len(stream.cached()) == 2
        assert len(session.connections) == 1
