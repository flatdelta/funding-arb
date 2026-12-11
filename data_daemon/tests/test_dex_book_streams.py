"""Tests for the edgeX and lighter book protocols."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges.edgex_books import EdgexBookStream
from data_daemon.infrastructure.exchanges.lighter_books import LighterBookStream


class _Ws:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


class TestEdgex:
    def test_a_depth_event_is_read(self) -> None:
        frame = {
            "type": "quote-event",
            "channel": "depth.30000001.15",
            "content": {"data": [{"bids": [{"price": "100", "size": "2"}], "asks": []}]},
        }

        parsed = EdgexBookStream().parse(frame)

        assert parsed is not None
        assert parsed[0] == "30000001"

    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "quote-event", "channel": "ticker.all.1s", "content": {"data": [{}]}},
            {"type": "ping", "time": "1"},
            {"type": "quote-event", "channel": "depth.1.15", "content": {}},
            {},
        ],
        ids=["ticker", "ping", "no-rows", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        parsed = EdgexBookStream().parse(frame)
        assert parsed is None or parsed[1:] == ([], [])

    @pytest.mark.asyncio
    async def test_the_ping_is_answered(self) -> None:
        """Unanswered it closes the socket mid-read, which here is the difference between 130 books and
        however many arrived first.
        """
        ws = _Ws()

        await EdgexBookStream().on_frame(ws, {"type": "ping", "time": "123"})

        assert ws.sent == [{"type": "pong", "time": "123"}]

    @pytest.mark.asyncio
    async def test_a_book_frame_needs_no_answer(self) -> None:
        ws = _Ws()

        await EdgexBookStream().on_frame(ws, {"type": "quote-event"})

        assert ws.sent == []

    def test_levels_are_objects_on_v2(self) -> None:
        stream = EdgexBookStream()
        book = ([{"price": "100", "size": "2"}], [{"price": "101", "size": "2"}])

        assert stream.bid_ask(book) == (100.0, 101.0)
        assert stream.depth_usd(book, 5.0) == pytest.approx(100 * 2 + 101 * 2)

    def test_v1_style_array_levels_still_parse(self) -> None:
        assert EdgexBookStream().level(["100", "2"]) == (100.0, 2.0)

    def test_one_subscribe_per_contract(self) -> None:
        assert EdgexBookStream().subscribe_messages(["30000001"]) == [
            {"type": "subscribe", "channel": "depth.30000001.15"}
        ]


class TestLighter:
    def test_a_book_snapshot_is_read(self) -> None:
        frame = {
            "type": "subscribed/order_book",
            "channel": "order_book:1",
            "order_book": {"code": 0, "bids": [{"price": "100", "size": "2"}], "asks": []},
        }

        parsed = LighterBookStream().parse(frame)

        assert parsed is not None
        assert parsed[0] == "1"

    @pytest.mark.parametrize(
        "frame",
        [
            {"type": "subscribed/market_stats", "channel": "market_stats:all"},
            {"type": "update/order_book", "channel": "order_book", "order_book": {}},
            {"type": "subscribed/order_book", "channel": "order_book:1", "order_book": None},
            {},
        ],
        ids=["stats", "no-market-in-channel", "no-book", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert LighterBookStream().parse(frame) is None

    def test_levels_are_objects(self) -> None:
        stream = LighterBookStream()
        book = ([{"price": "100", "size": "2"}], [{"price": "101", "size": "2"}])

        assert stream.bid_ask(book) == (100.0, 101.0)
        assert stream.level(["100", "2"]) is None

    def test_the_universe_is_split_across_connections(self) -> None:
        """The whole book per market is a lot of bytes - 2244 bids on ETH."""
        parts = LighterBookStream().chunks([str(i) for i in range(220)])

        assert [len(p) for p in parts] == [60, 60, 60, 40]

    def test_one_subscribe_per_market(self) -> None:
        assert LighterBookStream().subscribe_messages(["1"]) == [{"type": "subscribe", "channel": "order_book/1"}]

    @pytest.mark.asyncio
    async def test_where_they_connect(self) -> None:
        assert "edgex" in await EdgexBookStream().url_for(["1"])
        assert "zklighter" in await LighterBookStream().url_for(["1"])
