"""Tests for the backpack ``bookTicker`` socket reader."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import backpack_book_ticker
from data_daemon.infrastructure.exchanges.backpack_book_ticker import BackpackBookTicker


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    def __init__(self, frames: list[_FakeMsg]) -> None:
        self._frames = list(frames)
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def receive(self) -> _FakeMsg:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.sleep(3600)  # quiet socket; the drain budget ends the read
        raise AssertionError("unreachable")

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, frames: list[_FakeMsg]) -> None:
        self.ws = _FakeWs(frames)

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        return self.ws


def _quote(symbol: str, bid: str = "100.0", ask: str = "100.5") -> _FakeMsg:
    return _FakeMsg({"data": {"e": "bookTicker", "s": symbol, "b": bid, "B": "1", "a": ask, "A": "2"}})


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backpack_book_ticker, "_DRAIN_SEC", 0.15)


def _wire(monkeypatch: pytest.MonkeyPatch, frames: list[_FakeMsg]) -> _FakeSession:
    session = _FakeSession(frames)
    monkeypatch.setattr(backpack_book_ticker.aiohttp, "ClientSession", lambda: session)
    return session


_TWO = ["BTC_USDC_PERP", "ETH_USDC_PERP"]


class TestRead:
    @pytest.mark.asyncio
    async def test_one_subscribe_names_every_market(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, [_quote("BTC_USDC_PERP"), _quote("ETH_USDC_PERP")])

        quotes = await BackpackBookTicker().snapshot(_TWO)

        assert session.ws.sent == [
            {
                "method": "SUBSCRIBE",
                "params": ["bookTicker.BTC_USDC_PERP", "bookTicker.ETH_USDC_PERP"],
            }
        ]
        assert quotes == {"BTC_USDC_PERP": (100.0, 100.5), "ETH_USDC_PERP": (100.0, 100.5)}

    @pytest.mark.asyncio
    async def test_a_quiet_market_is_absent_not_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, [_quote("BTC_USDC_PERP")])

        assert sorted(await BackpackBookTicker().snapshot(_TWO)) == ["BTC_USDC_PERP"]

    @pytest.mark.asyncio
    async def test_first_frame_per_market_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            [_quote("BTC_USDC_PERP", "100.0"), _quote("BTC_USDC_PERP", "999.0")],
        )

        quotes = await BackpackBookTicker().snapshot(["BTC_USDC_PERP"])

        assert quotes["BTC_USDC_PERP"][0] == 100.0

    @pytest.mark.parametrize(
        "frame",
        [
            {"data": {"s": "BTC_USDC_PERP", "b": "0", "a": "100.5"}},
            {"data": {"s": "BTC_USDC_PERP", "b": "100.0", "a": "0"}},
            {"data": {"s": "BTC_USDC_PERP", "b": "101.0", "a": "100.5"}},  # crossed
            {"data": {"s": "BTC_USDC_PERP", "b": "not-a-price", "a": "100.5"}},
            {"data": {"b": "100.0", "a": "100.5"}},  # no symbol
            {"data": {}},
            {},
        ],
        ids=["no-bid", "no-ask", "crossed", "garbage-price", "no-symbol", "empty-data", "no-data"],
    )
    @pytest.mark.asyncio
    async def test_an_unusable_frame_quotes_nothing(self, monkeypatch: pytest.MonkeyPatch, frame: dict) -> None:
        _wire(monkeypatch, [_FakeMsg(frame)])

        assert await BackpackBookTicker().snapshot(["BTC_USDC_PERP"]) == {}

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence must not read as a venue with no markets."""
        _wire(monkeypatch, [_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await BackpackBookTicker().snapshot(_TWO)

    @pytest.mark.asyncio
    async def test_no_markets_means_no_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, [])

        assert await BackpackBookTicker().snapshot([]) == {}
        assert session.ws.sent == []


class TestCache:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, [_quote("BTC_USDC_PERP")])
        stream = BackpackBookTicker()

        first = await stream.snapshot(["BTC_USDC_PERP"])
        second = await stream.snapshot(["BTC_USDC_PERP"])

        assert first == second
        assert len(session.ws.sent) == 1


class TestSourceWiring:
    @staticmethod
    def _source(quotes: dict[str, tuple[float, float]] | None) -> Any:
        from unittest.mock import MagicMock

        from data_daemon.infrastructure.exchanges.ccxt_cex_source import BackpackCexSource

        src = BackpackCexSource()
        src._exchange = MagicMock()
        src._exchange.markets = {
            "BTC/USDC:USDC": {
                "swap": True,
                "linear": True,
                "id": "BTC_USDC_PERP",
                "base": "BTC",
                "quote": "USDC",
            }
        }

        class _Stream:
            @staticmethod
            async def snapshot(symbols: list[str]) -> dict[str, tuple[float, float]]:
                if quotes is None:
                    raise RuntimeError("socket down")
                return quotes

        src._book_ticker = _Stream()
        return src

    @pytest.mark.asyncio
    async def test_native_ids_are_translated_to_canonical_symbols(self) -> None:
        src = self._source({"BTC_USDC_PERP": (100.0, 100.5)})

        assert await src._fetch_bulk_bid_ask() == {"BTCUSDT": (100.0, 100.5)}

    @pytest.mark.asyncio
    async def test_a_quote_for_an_unknown_id_is_dropped(self) -> None:
        src = self._source({"WAT_USDC_PERP": (1.0, 2.0)})

        assert await src._fetch_bulk_bid_ask() == {}

    @pytest.mark.asyncio
    async def test_a_dead_socket_degrades_instead_of_emptying_the_venue(self) -> None:
        """OI keeps its own REST path, so the venue still publishes rows."""
        src = self._source(None)

        assert await src._fetch_bulk_bid_ask() == {}

    @pytest.mark.asyncio
    async def test_no_markets_loaded_means_no_socket(self) -> None:
        src = self._source({"BTC_USDC_PERP": (100.0, 100.5)})
        src._exchange.markets = {}

        assert await src._fetch_bulk_bid_ask() == {}
