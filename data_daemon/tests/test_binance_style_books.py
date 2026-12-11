"""Tests for the Binance-style ``@depth20`` socket reader."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from urllib.parse import unquote

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import book_stream
from data_daemon.infrastructure.exchanges.binance_style_books import BinanceStyleBookStream


_TS = datetime(2025, 6, 1, tzinfo=UTC)


def _stream() -> BinanceStyleBookStream:
    return BinanceStyleBookStream("aster", "wss://fstream.asterdex.com/stream?streams=")


def _book(bids: list | None = None, asks: list | None = None) -> tuple:
    return (
        [["100", "2"]] if bids is None else bids,
        [["101", "1"]] if asks is None else asks,
    )


class TestQuotes:
    def test_two_sided_book_quotes(self) -> None:
        assert _stream().bid_ask(_book()) == (100.0, 101.0)

    @pytest.mark.parametrize(
        "book",
        [
            ([], [["101", "1"]]),
            ([["100", "2"]], []),
            ([["102", "2"]], [["101", "1"]]),  # crossed
            ([["100"]], [["101", "1"]]),  # truncated level
        ],
        ids=["no-bid", "no-ask", "crossed", "short-level"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert _stream().bid_ask(book) == (0.0, 0.0)


class TestDepth:
    def test_sums_both_sides_in_usd(self) -> None:
        book = ([["99", "2"], ["98", "3"]], [["101", "1"], ["102", "4"]])

        assert _stream().depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_stops_at_the_band_edge(self) -> None:
        book = ([["100", "1"], ["50", "100"]], [["102", "1"], ["200", "100"]])

        assert _stream().depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert _stream().depth_usd(([], [["101", "1"]]), 1.0) == 0.0

    def test_malformed_levels_are_skipped_not_counted(self) -> None:
        book = (
            [["99", "2"], {"price": "98"}, ["98"], [None, "5"], ["98", "x"]],
            [["101", "1"]],
        )

        assert _stream().depth_usd(book, 5.0) == pytest.approx(99 * 2 + 101)


# transport


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


def _frame(symbol: str) -> _FakeMsg:
    """A real partial-depth frame: diff-stream fields, snapshot contents."""
    return _FakeMsg(
        {
            "stream": f"{symbol.lower()}@depth20",
            "data": {
                "e": "depthUpdate",
                "s": symbol.upper(),
                "U": 1,
                "u": 2,
                "pu": 0,
                "b": _book()[0],
                "a": _book()[1],
            },
        }
    )


class _FakeWs:
    def __init__(self, frames: list[_FakeMsg]) -> None:
        self._queue: asyncio.Queue[_FakeMsg] = asyncio.Queue()
        for frame in frames:
            self._queue.put_nowait(frame)

    async def receive(self) -> _FakeMsg:
        return await self._queue.get()

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    """Answers each connection with frames for the symbols in its URL."""

    def __init__(self, quiet: set[str] | None = None, frames: list[_FakeMsg] | None = None) -> None:
        self._quiet = quiet or set()
        self._scripted = frames
        self.urls: list[str] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        self.urls.append(url)
        if self._scripted is not None:
            return _FakeWs(list(self._scripted))
        streams = unquote(url.split("streams=")[1]).split("/")
        symbols = [s.split("@")[0].upper() for s in streams]
        return _FakeWs([_frame(s) for s in symbols if s not in self._quiet])


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BinanceStyleBookStream, "drain_sec", 0.15)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    quiet: set[str] | None = None,
    frames: list[_FakeMsg] | None = None,
) -> _FakeSession:
    session = _FakeSession(quiet, frames)
    monkeypatch.setattr(book_stream.aiohttp, "ClientSession", lambda: session)
    return session


def _symbols(n: int) -> list[str]:
    return [f"T{i}USDT" for i in range(n)]


class TestChunking:
    @pytest.mark.asyncio
    async def test_the_universe_is_split_at_the_documented_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """518 perps against 200 streams per connection is three sockets."""
        session = _wire(monkeypatch)

        books = await _stream().snapshot(_symbols(518))

        assert len(books) == 518
        assert len(session.urls) == 3
        counts = [len(unquote(u.split("streams=")[1]).split("/")) for u in session.urls]
        assert counts == [200, 200, 118]

    @pytest.mark.asyncio
    async def test_streams_are_named_in_the_url_and_lowercased(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing is sent to the venue, so its inbound message cap - ten a second - is never
        approached.
        """
        session = _wire(monkeypatch)

        await _stream().snapshot(["BTCUSDT", "ETHUSDT"])

        assert session.urls == ["wss://fstream.asterdex.com/stream?streams=btcusdt@depth20/ethusdt@depth20"]

    @pytest.mark.asyncio
    async def test_no_markets_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        assert await _stream().snapshot([]) == {}
        assert session.urls == []


class TestRead:
    @pytest.mark.asyncio
    async def test_a_frame_is_a_whole_top_of_book(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stamped as a depthUpdate with an update-id range, and still a snapshot: 20 levels a side,
        matching the REST book it replaced.
        """
        _wire(monkeypatch)

        books = await _stream().snapshot(["BTCUSDT"])

        assert _stream().bid_ask(books["BTCUSDT"]) == (100.0, 101.0)

    @pytest.mark.asyncio
    async def test_a_quiet_market_is_absent_not_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, quiet={"ETHUSDT"})

        assert sorted(await _stream().snapshot(["BTCUSDT", "ETHUSDT"])) == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_first_frame_per_stream_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        second = _FakeMsg(
            {"stream": "btcusdt@depth20", "data": {"s": "BTCUSDT", "b": [["999", "1"]], "a": [["1000", "1"]]}}
        )
        _wire(monkeypatch, frames=[_frame("BTCUSDT"), second])

        books = await _stream().snapshot(["BTCUSDT"])

        assert _stream().bid_ask(books["BTCUSDT"])[0] == 100.0

    @pytest.mark.asyncio
    async def test_a_frame_without_a_symbol_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, frames=[_FakeMsg({"stream": "x", "data": {}}), _FakeMsg({"result": None})])

        assert await _stream().snapshot(["BTCUSDT"]) == {}

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence must not read as markets with no books."""
        _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await _stream().snapshot(["BTCUSDT"])


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = _stream()

        first = await stream.snapshot(["BTCUSDT"])
        second = await stream.snapshot(["BTCUSDT"])

        assert first == second
        assert len(session.urls) == 1

    @pytest.mark.asyncio
    async def test_cached_never_opens_a_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = _stream()

        assert stream.cached() == {}
        await stream.snapshot(["BTCUSDT"])
        assert len(stream.cached()) == 1
        assert len(session.urls) == 1
