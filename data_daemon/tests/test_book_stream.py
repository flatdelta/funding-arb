"""Tests for the shared book-socket reader."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import book_stream
from data_daemon.infrastructure.exchanges.book_stream import BookStream


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    """Answers each subscribed market with a book, unless it is quiet."""

    def __init__(self, quiet: set[str], frames: list[_FakeMsg] | None) -> None:
        self._quiet = quiet
        self._scripted = frames is not None
        self.sent: list[dict] = []
        self.text_sent: list[str] = []
        self._queue: asyncio.Queue[_FakeMsg] = asyncio.Queue()
        for frame in frames or []:
            self._queue.put_nowait(frame)

    async def send_str(self, payload: str) -> None:
        self.text_sent.append(payload)

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)
        if self._scripted:
            return
        for market in payload["markets"]:
            if market not in self._quiet:
                self._queue.put_nowait(_FakeMsg({"m": market, "b": [["100", "2"]], "a": [["101", "1"]]}))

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
        self.urls: list[str] = []
        self.sockets: list[_FakeWs] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        self.urls.append(url)
        ws = _FakeWs(self._quiet, self._frames)
        self.sockets.append(ws)
        return ws


class _Stream(BookStream):
    """Minimal venue: one subscribe naming its markets, array levels."""

    drain_sec = 0.15

    def __init__(self, max_per_connection: int | None = None) -> None:
        super().__init__("fake")
        self.max_per_connection = max_per_connection

    async def url_for(self, markets: list[str]) -> str:
        return f"wss://fake/{len(markets)}"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"markets": markets}]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        market = frame.get("m")
        if not market:
            return None
        return str(market), frame.get("b") or [], frame.get("a") or []


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    quiet: set[str] | None = None,
    frames: list[_FakeMsg] | None = None,
) -> _FakeSession:
    session = _FakeSession(quiet, frames)
    monkeypatch.setattr(book_stream.aiohttp, "ClientSession", lambda: session)
    return session


class TestReading:
    @pytest.mark.asyncio
    async def test_every_answering_market_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        books = await _Stream().snapshot(["A", "B"])

        assert sorted(books) == ["A", "B"]
        assert session.sockets[0].sent == [{"markets": ["A", "B"]}]

    @pytest.mark.asyncio
    async def test_a_quiet_market_is_absent_not_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Several of these streams publish only when a book moves."""
        _wire(monkeypatch, quiet={"B"})

        assert sorted(await _Stream().snapshot(["A", "B"])) == ["A"]

    @pytest.mark.asyncio
    async def test_first_book_per_market_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            frames=[
                _FakeMsg({"m": "A", "b": [["100", "2"]], "a": [["101", "1"]]}),
                _FakeMsg({"m": "A", "b": [["999", "2"]], "a": [["1000", "1"]]}),
            ],
        )

        books = await _Stream().snapshot(["A"])

        assert _Stream().bid_ask(books["A"]) == (100.0, 101.0)

    @pytest.mark.asyncio
    async def test_unparseable_frames_are_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, frames=[_FakeMsg({"hello": "world"}), _FakeMsg({})])

        assert await _Stream().snapshot(["A"]) == {}

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty result would be indistinguishable from a venue whose markets have no books."""
        _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="fake ws closed"):
            await _Stream().snapshot(["A"])

    @pytest.mark.asyncio
    async def test_no_markets_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        assert await _Stream().snapshot([]) == {}
        assert session.urls == []


class TestChunking:
    @pytest.mark.asyncio
    async def test_without_a_ceiling_everything_rides_one_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        await _Stream().snapshot([f"M{i}" for i in range(500)])

        assert len(session.urls) == 1

    @pytest.mark.asyncio
    async def test_a_ceiling_splits_the_universe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """dydx answers 32 per connection and ignores the rest in silence, so exceeding a ceiling looks
        like markets without books.
        """
        session = _wire(monkeypatch)

        books = await _Stream(max_per_connection=32).snapshot([f"M{i}" for i in range(70)])

        assert len(books) == 70
        assert [len(ws.sent[0]["markets"]) for ws in session.sockets] == [32, 32, 6]


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = _Stream()

        first = await stream.snapshot(["A"])
        second = await stream.snapshot(["A"])

        assert first == second
        assert len(session.urls) == 1

    @pytest.mark.asyncio
    async def test_an_empty_read_is_not_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Caching nothing would blind the next cycle too."""
        stream = _Stream()
        _wire(monkeypatch, quiet={"A"})

        assert await stream.snapshot(["A"]) == {}
        assert stream.cached() == {}

    @pytest.mark.asyncio
    async def test_a_cache_older_than_the_cycle_is_not_served(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The enrichment pass stamps what it gets `depth_basis="book"`."""
        _wire(monkeypatch)
        stream = _Stream()

        await stream.snapshot(["A"])
        assert len(stream.cached()) == 1

        stream._read_at -= stream.cache_max_age_sec + 1

        assert stream.cached() == {}

    @pytest.mark.asyncio
    async def test_an_age_short_of_the_limit_still_serves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Enrichment runs minutes after the bulk pass, in the same cycle - the whole point of the
        cache is that it answers there.
        """
        _wire(monkeypatch)
        stream = _Stream()

        await stream.snapshot(["A"])
        stream._read_at -= stream.cache_max_age_sec - 1

        assert len(stream.cached()) == 1

    @pytest.mark.asyncio
    async def test_cached_never_opens_a_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)
        stream = _Stream()

        assert stream.cached() == {}
        await stream.snapshot(["A"])
        assert len(stream.cached()) == 1
        assert len(session.urls) == 1


class TestHeartbeat:
    @pytest.mark.asyncio
    async def test_a_frame_a_venue_chooses_to_skip_costs_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`decode` may return None for a frame that is not worth parsing - a keepalive, an ack - and
        the read simply carries on.
        """

        class _Skipping(_Stream):
            def decode(self, msg: object) -> dict | None:
                frame = super().decode(msg)
                return None if frame and frame.get("skip") else frame

        _wire(
            monkeypatch,
            frames=[
                _FakeMsg({"skip": True}),
                _FakeMsg({"m": "A", "b": [["100", "2"]], "a": [["101", "1"]]}),
            ],
        )

        assert sorted(await _Skipping().snapshot(["A"])) == ["A"]

    @pytest.mark.asyncio
    async def test_a_venue_that_needs_no_answer_sends_none(self) -> None:
        """Two venues answer a ping; the rest never see one, so the hook does nothing by default rather
        than being required.
        """
        ws = object()

        assert await _Stream().on_frame(ws, {"m": "A"}) is None


class TestMeasuring:
    def test_the_touch_is_taken_by_value_not_position(self) -> None:
        """apex ships bids descending over REST and ascending over its socket; reading position 0 there
        gives the worst price of 25.
        """
        stream = _Stream()
        ascending = ([["98", "1"], ["100", "2"]], [["101", "1"], ["102", "1"]])
        descending = ([["100", "2"], ["98", "1"]], [["101", "1"], ["102", "1"]])

        assert stream.bid_ask(ascending) == stream.bid_ask(descending) == (100.0, 101.0)

    @pytest.mark.parametrize(
        "book",
        [
            ([], [["101", "1"]]),
            ([["100", "2"]], []),
            ([["102", "2"]], [["101", "1"]]),
            ([["100"]], [["101", "1"]]),
        ],
        ids=["no-bid", "no-ask", "crossed", "truncated-level"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert _Stream().bid_ask(book) == (0.0, 0.0)

    def test_depth_sums_both_sides_in_usd(self) -> None:
        book = ([["99", "2"], ["98", "3"]], [["101", "1"], ["102", "4"]])

        assert _Stream().depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_depth_counts_only_what_is_inside_the_band(self) -> None:
        book = ([["100", "1"], ["50", "100"]], [["102", "1"], ["200", "100"]])

        assert _Stream().depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert _Stream().depth_usd(([], [["101", "1"]]), 1.0) == 0.0

    def test_malformed_levels_are_skipped_not_counted(self) -> None:
        book = ([["99", "2"], {"px": "98"}, ["98"], [None, "1"], ["0", "5"]], [["101", "1"]])

        assert _Stream().depth_usd(book, 5.0) == pytest.approx(99 * 2 + 101)


class TestObjectLevels:
    """Venues split roughly evenly between array levels and object ones."""

    class _ObjectStream(_Stream):
        def level(self, raw: Any) -> tuple[float, float] | None:
            if not isinstance(raw, dict):
                return None
            price = book_stream._to_float(raw.get("px"))
            size = book_stream._to_float(raw.get("sz"))
            return (price, size) if price and size is not None else None

    def test_a_subclass_can_redefine_a_level(self) -> None:
        stream = self._ObjectStream()
        book = ([{"px": "100", "sz": "2"}], [{"px": "101", "sz": "1"}])

        assert stream.bid_ask(book) == (100.0, 101.0)
        assert stream.depth_usd(book, 5.0) == pytest.approx(100 * 2 + 101)


class TestVenueVariations:
    """The differences the subclasses actually express."""

    class _UrlNamed(BookStream):
        """binance and aster name their streams in the URL and send nothing, which is what the base
        class does when a venue adds no messages.
        """

        drain_sec = 0.15

        def __init__(self) -> None:
            super().__init__("fake")

        async def url_for(self, markets: list[str]) -> str:
            return "wss://fake/stream?streams=" + "/".join(markets)

        def parse(self, frame: dict) -> tuple[str, list, list] | None:
            market = frame.get("m")
            return (str(market), frame.get("b") or [], frame.get("a") or []) if market else None

    class _Paced(_Stream):
        """hyperliquid and pacifica subscribe one market at a time."""

        pace_sec = 0.001

        def subscribe_messages(self, markets: list[str]) -> list[dict]:
            return [{"markets": [m]} for m in markets]

    @pytest.mark.asyncio
    async def test_a_venue_can_name_its_markets_in_the_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, frames=[_FakeMsg({"m": "A", "b": [["100", "2"]], "a": [["101", "1"]]})])

        assert sorted(await self._UrlNamed().snapshot(["A"])) == ["A"]
        assert session.urls == ["wss://fake/stream?streams=A"]
        assert session.sockets[0].sent == []

    @pytest.mark.asyncio
    async def test_a_venue_can_subscribe_one_market_at_a_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch)

        books = await self._Paced().snapshot(["A", "B"])

        assert sorted(books) == ["A", "B"]
        assert session.sockets[0].sent == [{"markets": ["A"]}, {"markets": ["B"]}]

    @pytest.mark.asyncio
    async def test_a_read_that_dies_stops_the_subscribe_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No point sending the rest down a socket that is already gone."""
        session = _wire(monkeypatch, frames=[_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError):
            await self._Paced().snapshot([f"M{i}" for i in range(50)])

        assert len(session.sockets[0].sent) < 50

    def test_a_non_numeric_price_is_not_a_level(self) -> None:
        assert _Stream().depth_usd(([["oops", "2"]], [["101", "1"]]), 5.0) == 0.0


class TestKeepAlive:
    """A venue that closes an idle connection will do it mid-read once a dozen of these run at once -
    bybit dropped to 35% coverage that way, having been at 100% when it was the only socket in
    flight.
    """

    class _Beating(_Stream):
        ping_interval_sec = 0.01
        ping_message = {"op": "ping"}

    @pytest.mark.asyncio
    async def test_a_venue_that_asks_for_a_ping_gets_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, quiet={"A"})

        await self._Beating().snapshot(["A"])

        assert {"op": "ping"} in session.sockets[0].sent

    @pytest.mark.asyncio
    async def test_a_venue_that_does_not_is_left_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, quiet={"A"})

        await _Stream().snapshot(["A"])

        assert session.sockets[0].sent == [{"markets": ["A"]}]


class TestRetry:
    """bybit and bitget both hung up mid-read at the same instant, which is not a venue limit - it is
    the daemon's own collection phase stalling the loop long enough for an established socket to
    look abandoned.
    """

    class _FlakyOnce(_Stream):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def _read(self, session: object, markets: list[str], books: dict) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("fake ws closed: 257")
            await super()._read(session, markets, books)

    class _AlwaysDead(_Stream):
        async def _read(self, session: object, markets: list[str], books: dict) -> None:
            raise RuntimeError("fake ws closed: 257")

    class _DropsMidRead(_Stream):
        def __init__(self, delivered: list[str]) -> None:
            super().__init__()
            self._delivered = delivered
            self.asked: list[list[str]] = []

        async def _read(self, session: object, markets: list[str], books: dict) -> None:
            self.asked.append(list(markets))
            for market in markets:
                if market in self._delivered:
                    books.setdefault(market, ([], []))
            raise RuntimeError("fake ws closed: 257")

    @pytest.mark.asyncio
    async def test_one_hang_up_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch)
        stream = self._FlakyOnce()

        books = await stream.snapshot(["A"])

        assert sorted(books) == ["A"]
        assert stream.attempts == 2

    @pytest.mark.asyncio
    async def test_a_second_failure_is_real_and_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch)

        with pytest.raises(RuntimeError, match="closed"):
            await self._AlwaysDead().snapshot(["A"])

    @pytest.mark.asyncio
    async def test_what_arrived_before_the_drop_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A dropped socket does not un-read the books it already sent."""
        _wire(monkeypatch)
        stream = self._DropsMidRead(["A", "B"])

        books = await stream.snapshot(["A", "B", "C"])

        assert sorted(books) == ["A", "B"]

    @pytest.mark.asyncio
    async def test_a_drop_after_everything_arrived_needs_no_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A socket can die after delivering the whole request - the books are data, nothing is
        missing, and a second connection would be spent on an empty shopping list.
        """
        _wire(monkeypatch)
        stream = self._DropsMidRead(["A", "B"])

        books = await stream.snapshot(["A", "B"])

        assert sorted(books) == ["A", "B"]
        assert stream.asked == [["A", "B"]]

    @pytest.mark.asyncio
    async def test_the_retry_asks_only_for_what_is_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Re-subscribing the whole universe is what made one drop cost the venue: the second attempt
        inherits the first one's odds.
        """
        _wire(monkeypatch)
        stream = self._DropsMidRead(["A", "B"])

        await stream.snapshot(["A", "B", "C"])

        assert stream.asked == [["A", "B", "C"], ["C"]]

    @pytest.mark.asyncio
    async def test_a_string_ping_is_sent_as_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """bitget's heartbeat is the bare word `ping`, not JSON."""

        class _TextBeat(_Stream):
            ping_interval_sec = 0.01
            ping_message = "ping"

        session = _wire(monkeypatch, quiet={"A"})

        await _TextBeat().snapshot(["A"])

        assert "ping" in getattr(session.sockets[0], "text_sent", [])
