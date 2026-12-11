from __future__ import annotations

import asyncio
import json

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.book_stream import fresh_or_empty


log = structlog.get_logger()

_WS_URL = "wss://api.hyperliquid.xyz/ws"

# The venue allows 2000 outbound messages a minute across all connections. One
# subscribe every 40ms is 25/s, comfortably inside it, and puts 177 coins on
# the wire in about seven seconds.
_SUBSCRIBE_PACE_SEC = 0.04

# All 177 coins answered in 7.8s when measured; this is the ceiling, not the
# expectation.
_DRAIN_SEC = 20.0

_WS_TIMEOUT_SEC = 25.0


Book = tuple[list, list]


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _parse_side(levels: list) -> list[tuple[float, float]]:
    """This venue's level dialect - ``{"px": ..., "sz": ...}`` - parsed for ``book_math.measure_book``,
    which owns the arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _to_float(level.get("px"))
        size = _to_float(level.get("sz"))
        if price and size is not None:
            out.append((price, size))
    return out


class HyperliquidBookStream:
    """Cached reader for ``l2Book`` across every coin, on one connection."""

    def __init__(self) -> None:
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="hyperliquid")

    def cached(self) -> dict[str, Book]:
        """What the last read produced, without opening anything."""
        return fresh_or_empty(self._books, self._read_at, venue="hyperliquid")

    async def snapshot(self, coins: list[str]) -> dict[str, Book]:
        """Every coin's book, re-read at most once per TTL."""
        if not coins:
            return {}
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._books
        books = await self._read(coins)
        missing = len(coins) - len(books)
        if missing:
            self._log.info("hl_books_missing", coins=missing, of=len(coins))
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _read(self, coins: list[str]) -> dict[str, Book]:
        books: dict[str, Book] = {}
        complete = asyncio.Event()
        async with aiohttp.ClientSession() as session, session.ws_connect(_WS_URL, heartbeat=None) as ws:
            reader = asyncio.ensure_future(self._collect(ws, books, len(coins), complete))
            waiter = asyncio.ensure_future(complete.wait())
            try:
                for coin in coins:
                    if reader.done():
                        break
                    await ws.send_json({"method": "subscribe", "subscription": {"type": "l2Book", "coin": coin}})
                    await asyncio.sleep(_SUBSCRIBE_PACE_SEC)
                await asyncio.wait({reader, waiter}, timeout=_DRAIN_SEC, return_when=asyncio.FIRST_COMPLETED)
                if reader.done():
                    reader.result()
            finally:
                waiter.cancel()
                reader.cancel()
        return books

    @staticmethod
    async def _collect(
        ws: aiohttp.ClientWebSocketResponse,
        books: dict[str, Book],
        expected: int,
        complete: asyncio.Event,
    ) -> None:
        """First frame per coin wins; each carries the whole top of book."""
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
            if msg.type is not aiohttp.WSMsgType.TEXT:
                raise RuntimeError(f"hyperliquid ws closed: {msg.type}")
            payload = json.loads(msg.data)
            if payload.get("channel") != "l2Book":
                continue
            data = payload.get("data") or {}
            coin = data.get("coin")
            levels = data.get("levels") or []
            if not coin or len(levels) < 2:
                continue
            books.setdefault(str(coin), (levels[0] or [], levels[1] or []))
            if len(books) >= expected:
                complete.set()

    @staticmethod
    def bid_ask(book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        bids, asks = book
        bid = _to_float(bids[0].get("px")) if bids and isinstance(bids[0], dict) else None
        ask = _to_float(asks[0].get("px")) if asks and isinstance(asks[0], dict) else None
        if not bid or not ask or not (ask > bid > 0):
            return 0.0, 0.0
        return bid, ask

    @staticmethod
    def depth_usd(book: Book, depth_range_pct: float) -> float:
        """Resting notional within ``depth_range_pct`` of mid, both sides - the arithmetic lives in
        ``book_math.measure_book``.
        """
        bids, asks = book
        return measure_book(_parse_side(bids), _parse_side(asks), band_pct=depth_range_pct).depth_usd
