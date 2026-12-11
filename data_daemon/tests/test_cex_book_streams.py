"""Tests for the four CEX book protocols that are neither Binance nor bybit."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges import cex_book_streams as mod
from data_daemon.infrastructure.exchanges.book_stream import BookStream
from data_daemon.infrastructure.exchanges.cex_book_streams import (
    BitgetBookStream,
    GateBookStream,
    MexcBookStream,
    OkxBookStream,
    PhemexBookStream,
)


class TestOkx:
    def test_a_snapshot_is_read(self) -> None:
        frame = {
            "arg": {"channel": "books", "instId": "BTC-USDT-SWAP"},
            "action": "snapshot",
            "data": [{"bids": [["100", "2", "0", "1"]], "asks": [["101", "1", "0", "1"]]}],
        }

        parsed = OkxBookStream().parse(frame)

        assert parsed is not None
        assert parsed[0] == "BTC-USDT-SWAP"

    def test_an_update_is_not(self) -> None:
        frame = {"arg": {"instId": "BTC-USDT-SWAP"}, "action": "update", "data": [{}]}

        assert OkxBookStream().parse(frame) is None

    def test_extra_fields_on_a_level_are_ignored(self) -> None:
        """Levels are [price, size, liquidated, orders]; only the first two carry the book."""
        stream = OkxBookStream()
        book = ([["100", "2", "0", "1"]], [["101", "2", "0", "3"]])

        assert stream.bid_ask(book) == (100.0, 101.0)
        assert stream.depth_usd(book, 5.0) == pytest.approx(100 * 2 + 101 * 2)

    def test_the_universe_is_split_across_connections(self) -> None:
        """Not a stated limit: 400 levels per market is simply more than one connection delivers in
        time. 421 markets at once gave 23 snapshots in twenty seconds.
        """
        parts = OkxBookStream().chunks([f"M{i}" for i in range(421)])

        assert len(parts) == 8
        assert max(len(p) for p in parts) == 60


class TestBitget:
    def test_a_snapshot_is_read(self) -> None:
        frame = {
            "arg": {"instType": "USDT-FUTURES", "channel": "books", "instId": "BTCUSDT"},
            "action": "snapshot",
            "data": [{"bids": [["100", "2"]], "asks": [["101", "1"]]}],
        }

        assert BitgetBookStream().parse(frame) == ("BTCUSDT", [["100", "2"]], [["101", "1"]])

    def test_an_update_is_not(self) -> None:
        frame = {"arg": {"instId": "BTCUSDT"}, "action": "update", "data": [{}]}

        assert BitgetBookStream().parse(frame) is None

    def test_subscribes_are_batched(self) -> None:
        """One message naming all 733 markets is accepted and answered with nothing at all; a hundred
        at a time returns every one.
        """
        messages = BitgetBookStream().subscribe_messages([f"M{i}" for i in range(250)])

        assert [len(m["args"]) for m in messages] == [100, 100, 50]
        assert all(a["channel"] == "books" for m in messages for a in m["args"])

    def test_one_batch_when_the_venue_is_small(self) -> None:
        assert len(BitgetBookStream().subscribe_messages(["BTCUSDT"])) == 1


class TestGate:
    def test_a_book_event_is_read(self) -> None:
        frame = {
            "channel": "futures.order_book",
            "event": "all",
            "result": {
                "contract": "BTC_USDT",
                "bids": [{"p": "100", "s": 2}],
                "asks": [{"p": "101", "s": 1}],
            },
        }

        parsed = GateBookStream().parse(frame)

        assert parsed is not None
        assert parsed[0] == "BTC_USDT"

    @pytest.mark.parametrize(
        "frame",
        [
            {"channel": "futures.order_book", "event": "subscribe", "result": {"status": "success"}},
            {"channel": "futures.tickers", "event": "all", "result": {"contract": "BTC_USDT"}},
            {"channel": "futures.order_book", "event": "all", "result": {}},
            {"channel": "futures.order_book", "event": "all", "result": "oops"},
        ],
        ids=["ack", "other-channel", "no-contract", "not-an-object"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert GateBookStream().parse(frame) is None

    def test_levels_are_objects_here(self) -> None:
        stream = GateBookStream()
        book = ([{"p": "100", "s": 2}], [{"p": "101", "s": 2}])

        assert stream.bid_ask(book) == (100.0, 101.0)
        assert stream.depth_usd(book, 5.0) == pytest.approx(100 * 2 + 101 * 2)
        assert stream.level(["100", "2"]) is None

    def test_it_asks_for_fifty_levels_per_contract(self) -> None:
        messages = GateBookStream().subscribe_messages(["BTC_USDT", "ETH_USDT"])

        assert [m["payload"] for m in messages] == [["BTC_USDT", "50", "0"], ["ETH_USDT", "50", "0"]]


class TestMexc:
    def test_a_full_depth_push_is_read(self) -> None:
        frame = {
            "channel": "push.depth.full",
            "symbol": "BTC_USDT",
            "data": {"bids": [[100, 2, 1]], "asks": [[101, 1, 1]]},
        }

        parsed = MexcBookStream().parse(frame)

        assert parsed is not None
        assert parsed[0] == "BTC_USDT"

    def test_an_incremental_push_is_not(self) -> None:
        assert MexcBookStream().parse({"channel": "push.depth", "symbol": "BTC_USDT"}) is None

    def test_it_asks_for_fifty_because_a_hundred_returns_nothing(self) -> None:
        messages = MexcBookStream().subscribe_messages(["BTC_USDT"])

        assert messages == [{"method": "sub.depth.full", "param": {"symbol": "BTC_USDT", "limit": 50}}]


class TestEndpointsAndGuards:
    """Every venue's URL, and the frames each must refuse."""

    @pytest.mark.parametrize(
        ("stream", "url"),
        [
            (OkxBookStream(), "wss://ws.okx.com:8443/ws/v5/public"),
            (BitgetBookStream(), "wss://ws.bitget.com/v2/ws/public"),
            (GateBookStream(), "wss://fx-ws.gateio.ws/v4/ws/usdt"),
            (MexcBookStream(), "wss://contract.mexc.com/edge"),
            (PhemexBookStream(), "wss://ws.phemex.com"),
        ],
        ids=["okx", "bitget", "gate", "mexc", "phemex"],
    )
    @pytest.mark.asyncio
    async def test_where_each_one_connects(self, stream: object, url: str) -> None:
        assert await stream.url_for(["ANY"]) == url

    @pytest.mark.parametrize("stream", [OkxBookStream(), BitgetBookStream()], ids=["okx", "bitget"])
    def test_a_snapshot_without_an_instrument_is_ignored(self, stream: object) -> None:
        assert stream.parse({"action": "snapshot", "arg": {}, "data": [{}]}) is None

    def test_okx_asks_for_the_books_channel(self) -> None:
        messages = OkxBookStream().subscribe_messages(["BTC-USDT-SWAP"])

        assert messages == [{"op": "subscribe", "args": [{"channel": "books", "instId": "BTC-USDT-SWAP"}]}]

    def test_mexc_ignores_a_push_without_a_symbol(self) -> None:
        assert MexcBookStream().parse({"channel": "push.depth.full", "data": {}}) is None

    def test_gate_levels_reject_a_missing_price(self) -> None:
        assert GateBookStream().level({"s": 2}) is None


class TestPhemex:
    def test_a_snapshot_is_read(self) -> None:
        frame = {
            "symbol": "BTCUSDT",
            "type": "snapshot",
            "orderbook_p": {"bids": [["100", "2"]], "asks": [["101", "1"]]},
        }

        assert PhemexBookStream().parse(frame) == ("BTCUSDT", [["100", "2"]], [["101", "1"]])

    @pytest.mark.parametrize(
        "frame",
        [
            {"symbol": "BTCUSDT", "type": "incremental", "orderbook_p": {"bids": [], "asks": []}},
            {"type": "snapshot", "orderbook_p": {"bids": []}},
            {"symbol": "BTCUSDT", "type": "snapshot"},
            {"id": 1, "result": {"status": "success"}},
        ],
        ids=["incremental", "no-symbol", "no-book", "ack"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert PhemexBookStream().parse(frame) is None

    @pytest.mark.asyncio
    async def test_only_symbols_the_venue_quotes_are_asked_for(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One unserved symbol closes the whole connection here - not the subscription, the connection
        - with no error frame first. ccxt lists 862 perps and the venue quotes 468.
        """
        stream = PhemexBookStream()
        asked: list[list[str]] = []

        async def _quoted() -> set[str]:
            return {"BTCUSDT", "ETHUSDT"}

        async def _super(markets: list[str]) -> dict:
            asked.append(markets)
            return {}

        monkeypatch.setattr(stream, "_quoted", _quoted)
        monkeypatch.setattr(BookStream, "snapshot", lambda _self, markets: _super(markets))

        await stream.snapshot(["BTCUSDT", "0GUSDT", "ETHUSDT"])

        assert asked == [["BTCUSDT", "ETHUSDT"]]

    @pytest.mark.asyncio
    async def test_the_quoted_list_comes_from_the_venue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Resp:
            async def __aenter__(self) -> object:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            async def json(self, content_type: object = None) -> dict:
                return {"result": [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}, {"nope": 1}]}

        class _Session:
            async def __aenter__(self) -> object:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def get(self, url: str) -> object:
                assert url.endswith("/md/v3/ticker/24hr/all")
                return _Resp()

        monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: _Session())

        assert await PhemexBookStream()._quoted() == {"BTCUSDT", "ETHUSDT"}

    def test_it_asks_for_the_linear_channel_not_the_inverse_one(self) -> None:
        """`orderbook.subscribe` serves inverse contracts and quotes scaled integers - 633216000 for a
        price of 63321.6.
        """
        messages = PhemexBookStream().subscribe_messages(["BTCUSDT"])

        assert messages == [{"id": 0, "method": "orderbook_p.subscribe", "params": ["BTCUSDT", True]}]
