"""Tests for the three venues that do not simply speak JSON over a socket."""

from __future__ import annotations

import gzip
import json
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import cex_book_streams_gzip as mod
from data_daemon.infrastructure.exchanges.cex_book_streams_gzip import (
    BingxBookStream,
    HtxBookStream,
    KucoinBookStream,
)


class _Msg:
    def __init__(self, data: Any, kind: object) -> None:
        self.data = data
        self.type = kind


def _binary(payload: object) -> _Msg:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return _Msg(gzip.compress(raw.encode()), aiohttp.WSMsgType.BINARY)


class _Ws:
    def __init__(self) -> None:
        self.json_sent: list[dict] = []
        self.text_sent: list[str] = []

    async def send_json(self, payload: dict) -> None:
        self.json_sent.append(payload)

    async def send_str(self, payload: str) -> None:
        self.text_sent.append(payload)


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type: object = None) -> Any:
        return self._payload


class _Session:
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.posted: list[str] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def post(self, url: str) -> _Resp:
        self.posted.append(url)
        return _Resp(self._payload)


class TestKucoin:
    @pytest.mark.asyncio
    async def test_the_endpoint_is_minted_per_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The venue hands out an address and a short-lived token, and refuses a connection without
        them.
        """
        session = _Session({"data": {"token": "T0K3N", "instanceServers": [{"endpoint": "wss://ws-api-futures"}]}})
        monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: session)

        url = await KucoinBookStream().url_for(["XBTUSDTM"])

        assert url == "wss://ws-api-futures?token=T0K3N"
        assert session.posted == ["https://api-futures.kucoin.com/api/v1/bullet-public"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [{"data": {}}, {"data": {"token": "T", "instanceServers": []}}, {}, None],
        ids=["empty", "no-servers", "no-data", "null"],
    )
    async def test_a_refused_token_raises_rather_than_connecting_blind(
        self, monkeypatch: pytest.MonkeyPatch, payload: Any
    ) -> None:
        monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: _Session(payload))

        with pytest.raises(RuntimeError, match="token"):
            await KucoinBookStream().url_for(["XBTUSDTM"])

    def test_the_market_is_read_off_the_topic(self) -> None:
        frame = {
            "type": "message",
            "topic": "/contractMarket/level2Depth50:XBTUSDTM",
            "data": {"bids": [["100", 2]], "asks": [["101", 1]]},
        }

        assert KucoinBookStream().parse(frame) == ("XBTUSDTM", [["100", 2]], [["101", 1]])

    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "ack", "topic": "/contractMarket/level2Depth50:XBTUSDTM"},
            {"type": "message", "topic": "welcome"},
            {},
        ],
        ids=["ack", "no-market-in-topic", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert KucoinBookStream().parse(frame) is None

    def test_one_topic_per_market(self) -> None:
        messages = KucoinBookStream().subscribe_messages(["XBTUSDTM", "ETHUSDTM"])

        assert [m["topic"] for m in messages] == [
            "/contractMarket/level2Depth50:XBTUSDTM",
            "/contractMarket/level2Depth50:ETHUSDTM",
        ]


class TestHtx:
    def test_a_compressed_frame_is_read(self) -> None:
        frame = {"ch": "market.BTC-USDT.depth.step0", "tick": {"bids": [[100, 2]], "asks": [[101, 1]]}}

        assert HtxBookStream().decode(_binary(frame)) == frame

    def test_the_market_is_read_off_the_channel(self) -> None:
        frame = {"ch": "market.BTC-USDT.depth.step0", "tick": {"bids": [[100, 2]], "asks": [[101, 1]]}}

        assert HtxBookStream().parse(frame) == ("BTC-USDT", [[100, 2]], [[101, 1]])

    @pytest.mark.parametrize(
        "frame",
        [{"ch": "market.BTC-USDT.trade.detail"}, {"ch": "market.X.depth.step0", "tick": "no"}, {}],
        ids=["other-channel", "no-tick", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert HtxBookStream().parse(frame) is None

    def test_an_uncompressed_frame_is_read_too(self) -> None:
        """The venue compresses everything today; the transport does not assume it will keep doing so."""
        frame = {"ch": "market.BTC-USDT.depth.step0", "tick": {"bids": [], "asks": []}}

        assert HtxBookStream().decode(_Msg(json.dumps(frame), aiohttp.WSMsgType.TEXT)) == frame

    def test_a_closed_socket_raises(self) -> None:
        with pytest.raises(RuntimeError, match="closed"):
            HtxBookStream().decode(_Msg(b"", aiohttp.WSMsgType.CLOSED))

    def test_one_subscribe_per_market(self) -> None:
        assert HtxBookStream().subscribe_messages(["BTC-USDT"]) == [
            {"sub": "market.BTC-USDT.depth.step0", "id": "BTC-USDT"}
        ]

    @pytest.mark.asyncio
    async def test_the_heartbeat_is_answered(self) -> None:
        """Unanswered, the venue closes the connection part-way through a read and takes the rest of
        the markets with it.
        """
        ws = _Ws()

        await HtxBookStream().on_frame(ws, {"ping": 1700000000})

        assert ws.json_sent == [{"pong": 1700000000}]

    @pytest.mark.asyncio
    async def test_a_book_frame_needs_no_answer(self) -> None:
        ws = _Ws()

        await HtxBookStream().on_frame(ws, {"ch": "market.BTC-USDT.depth.step0"})

        assert ws.json_sent == []


class TestBingx:
    def test_a_compressed_book_is_read(self) -> None:
        frame = {"dataType": "BTC-USDT@depth20", "data": {"bids": [["100", "2"]], "asks": [["101", "1"]]}}

        assert BingxBookStream().decode(_binary(frame)) == frame

    def test_the_heartbeat_arrives_compressed_and_is_not_json(self) -> None:
        """This is what silently emptied the venue: a gzip frame holding the four characters `Ping`,
        handed to a JSON parser.
        """
        assert BingxBookStream().decode(_binary("Ping")) == {"__text__": "Ping"}

    @pytest.mark.asyncio
    async def test_the_heartbeat_is_answered_in_kind(self) -> None:
        ws = _Ws()

        await BingxBookStream().on_frame(ws, {"__text__": "Ping"})

        assert ws.text_sent == ["Pong"]

    @pytest.mark.asyncio
    async def test_a_book_frame_needs_no_answer(self) -> None:
        ws = _Ws()

        await BingxBookStream().on_frame(ws, {"dataType": "BTC-USDT@depth20"})

        assert ws.text_sent == []

    def test_the_market_is_read_off_the_data_type(self) -> None:
        frame = {"dataType": "BTC-USDT@depth20", "data": {"bids": [["100", "2"]], "asks": [["101", "1"]]}}

        assert BingxBookStream().parse(frame) == ("BTC-USDT", [["100", "2"]], [["101", "1"]])

    @pytest.mark.parametrize(
        "frame",
        [{"dataType": "BTC-USDT@trade"}, {"dataType": "BTC-USDT@depth20", "data": None}, {}],
        ids=["other-stream", "no-data", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert BingxBookStream().parse(frame) is None

    def test_a_closed_socket_still_raises(self) -> None:
        with pytest.raises(RuntimeError, match="closed"):
            BingxBookStream().decode(_Msg(b"", aiohttp.WSMsgType.CLOSED))

    def test_one_subscribe_per_market(self) -> None:
        assert BingxBookStream().subscribe_messages(["BTC-USDT"]) == [
            {"id": "BTC-USDT", "reqType": "sub", "dataType": "BTC-USDT@depth20"}
        ]

    @pytest.mark.asyncio
    async def test_where_the_gzip_venues_connect(self) -> None:
        assert await HtxBookStream().url_for(["X"]) == "wss://api.hbdm.com/linear-swap-ws"
        assert await BingxBookStream().url_for(["X"]) == "wss://open-api-swap.bingx.com/swap-market"
