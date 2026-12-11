"""Tests for the bybit book protocol."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from data_daemon.infrastructure.exchanges.bybit_books import BybitBookStream


_TS = datetime(2025, 6, 1, tzinfo=UTC)


class TestProtocol:
    def test_a_snapshot_is_read(self) -> None:
        frame = {
            "topic": "orderbook.50.BTCUSDT",
            "type": "snapshot",
            "data": {"s": "BTCUSDT", "b": [["100", "2"]], "a": [["101", "1"]]},
        }

        assert BybitBookStream().parse(frame) == ("BTCUSDT", [["100", "2"]], [["101", "1"]])

    def test_a_delta_is_not(self) -> None:
        """orderbook.50 sends one snapshot then deltas forever."""
        frame = {
            "topic": "orderbook.50.BTCUSDT",
            "type": "delta",
            "data": {"s": "BTCUSDT", "b": [["100", "0"]], "a": []},
        }

        assert BybitBookStream().parse(frame) is None

    @pytest.mark.parametrize(
        "frame",
        [{"type": "snapshot", "data": {}}, {"type": "snapshot"}, {"op": "subscribe"}, {}],
        ids=["no-symbol", "no-data", "ack", "empty"],
    )
    def test_frames_that_carry_no_book_are_ignored(self, frame: dict) -> None:
        assert BybitBookStream().parse(frame) is None

    def test_the_subscribe_names_every_market_in_one_message(self) -> None:
        messages = BybitBookStream().subscribe_messages(["BTCUSDT", "ETHUSDT"])

        assert messages == [{"op": "subscribe", "args": ["orderbook.50.BTCUSDT", "orderbook.50.ETHUSDT"]}]


class TestChunking:
    def test_the_venue_is_split_into_drainable_connections(self) -> None:
        stream = BybitBookStream()

        parts = stream.chunks([f"SYM{i}USDT" for i in range(712)])

        assert len(parts) == 8
        assert max(len(p) for p in parts) <= 100
        assert sum(len(p) for p in parts) == 712

    def test_a_universe_that_outgrows_the_char_limit_is_split_further(self) -> None:
        """The count rule is ours; the character limit is the venue's, and a wide enough name crosses
        it inside a hundred markets.
        """
        stream = BybitBookStream()
        wide = [f"{'X' * 400}{i}USDT" for i in range(6)]  # one topic ~ 420 chars

        parts = stream.chunks(wide * 20)  # 120 markets -> count rule makes [100, 20]

        assert len(parts) > 2  # the char rule split further, inside the count chunks
        for part in parts:
            args = [f"orderbook.50.{s}" for s in part]
            assert len(json.dumps(args)) <= 21_000
        assert sum(len(p) for p in parts) == 120

    def test_no_markets_is_no_chunks(self) -> None:
        assert BybitBookStream().chunks([]) == []

    @pytest.mark.asyncio
    async def test_every_chunk_goes_to_the_one_public_linear_stream(self) -> None:
        assert await BybitBookStream().url_for(["BTCUSDT"]) == "wss://stream.bybit.com/v5/public/linear"

    def test_a_single_market_is_never_dropped_for_being_long(self) -> None:
        assert BybitBookStream().chunks(["X" * 30_000]) == [["X" * 30_000]]
