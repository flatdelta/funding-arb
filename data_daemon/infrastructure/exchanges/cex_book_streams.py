"""Book protocols for the CEX venues that speak neither Binance nor bybit."""

from __future__ import annotations

import time
from typing import Any

import aiohttp

from data_daemon.infrastructure.exchanges.book_stream import Book, BookStream, _to_float


# The venue's own list of what it currently quotes.
_PHEMEX_TICKERS = "https://api.phemex.com/md/v3/ticker/24hr/all"


class OkxBookStream(BookStream):
    """``books`` on the v5 public feed: 400 levels, snapshot then updates."""

    max_per_connection = 60
    drain_sec = 45.0

    def __init__(self) -> None:
        super().__init__("okx")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://ws.okx.com:8443/ws/v5/public"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"op": "subscribe", "args": [{"channel": "books", "instId": m} for m in markets]}]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("action") != "snapshot":
            return None
        inst = (frame.get("arg") or {}).get("instId")
        data = (frame.get("data") or [{}])[0]
        if not inst:
            return None
        return str(inst), data.get("bids") or [], data.get("asks") or []


# One subscribe naming every market is silently ignored; a hundred at a time is
# answered in full.
_BITGET_ARGS_PER_MESSAGE = 100


class BitgetBookStream(BookStream):
    """``books`` on the v2 public feed: 500 levels, snapshot then updates."""

    # 733 markets take about 27s to arrive in full, so a 25s budget cut the
    # venue off at a third of them.
    drain_sec = 45.0
    pace_sec = 0.05

    # This venue closes an idle connection, and a 27-second read leaves plenty
    # of idle when the daemon's own phase stalls the loop.
    ping_interval_sec = 15.0
    ping_message = "ping"

    max_per_connection = 100

    def __init__(self) -> None:
        super().__init__("bitget")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://ws.bitget.com/v2/ws/public"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        """Batched: one message naming all 733 markets is accepted and answered with nothing at all,
        while the same list in batches of a hundred returns every one of them.
        """
        return [
            {
                "op": "subscribe",
                "args": [
                    {"instType": "USDT-FUTURES", "channel": "books", "instId": m}
                    for m in markets[i : i + _BITGET_ARGS_PER_MESSAGE]
                ],
            }
            for i in range(0, len(markets), _BITGET_ARGS_PER_MESSAGE)
        ]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("action") != "snapshot":
            return None
        inst = (frame.get("arg") or {}).get("instId")
        data = (frame.get("data") or [{}])[0]
        if not inst:
            return None
        return str(inst), data.get("bids") or [], data.get("asks") or []


class GateBookStream(BookStream):
    """``futures.order_book``: one subscribe per contract, 50 levels."""

    drain_sec = 20.0
    pace_sec = 0.01

    # 897 markets on one socket - see the note on bitget above.
    max_per_connection = 100

    def __init__(self) -> None:
        super().__init__("gate")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://fx-ws.gateio.ws/v4/ws/usdt"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        now = int(time.time())
        return [
            {
                "time": now,
                "channel": "futures.order_book",
                "event": "subscribe",
                "payload": [m, "50", "0"],
            }
            for m in markets
        ]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("channel") != "futures.order_book" or frame.get("event") != "all":
            return None
        result = frame.get("result")
        if not isinstance(result, dict) or not result.get("contract"):
            return None
        return str(result["contract"]), result.get("bids") or [], result.get("asks") or []

    def level(self, raw: Any) -> tuple[float, float] | None:
        if not isinstance(raw, dict):
            return None
        price = _to_float(raw.get("p"))
        size = _to_float(raw.get("s"))
        return (price, size) if price and price > 0 and size is not None else None


class MexcBookStream(BookStream):
    """``sub.depth.full``: one subscribe per contract, 50 levels."""

    drain_sec = 20.0
    pace_sec = 0.01

    def __init__(self) -> None:
        super().__init__("mexc")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://contract.mexc.com/edge"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"method": "sub.depth.full", "param": {"symbol": m, "limit": 50}} for m in markets]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("channel") != "push.depth.full":
            return None
        symbol = frame.get("symbol")
        data = frame.get("data") or {}
        if not symbol:
            return None
        return str(symbol), data.get("bids") or [], data.get("asks") or []


class PhemexBookStream(BookStream):
    """``orderbook_p.subscribe``: the whole book, not a slice of it."""

    max_per_connection = 60
    pace_sec = 0.02
    drain_sec = 45.0

    def __init__(self) -> None:
        super().__init__("phemex")

    async def snapshot(self, markets: list[str]) -> dict[str, Book]:
        """Only ever ask for what the venue says it is quoting."""
        quoted = await self._quoted()
        return await super().snapshot([m for m in markets if m in quoted])

    async def _quoted(self) -> set[str]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(_PHEMEX_TICKERS) as resp,
        ):
            payload = await resp.json(content_type=None)
        rows = (payload or {}).get("result") or (payload or {}).get("data") or []
        return {str(row.get("symbol")) for row in rows if isinstance(row, dict) and row.get("symbol")}

    async def url_for(self, markets: list[str]) -> str:
        return "wss://ws.phemex.com"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"id": i, "method": "orderbook_p.subscribe", "params": [m, True]} for i, m in enumerate(markets)]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("type") != "snapshot":
            return None
        book = frame.get("orderbook_p")
        symbol = frame.get("symbol")
        if not symbol or not isinstance(book, dict):
            return None
        return str(symbol), book.get("bids") or [], book.get("asks") or []
