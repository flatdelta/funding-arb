"""dYdX order books over a handful of sockets."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.book_stream import fresh_or_empty


log = structlog.get_logger()

_WS_URL = "wss://indexer.dydx.trade/v4/ws"

# Measured ceiling, not a documented one: beyond this a connection accepts the
# subscribe and never answers it.
_MAX_SUBSCRIPTIONS = 32

# The venue documents 2 subscriptions per connection+channel+id per second.
# Different ids are not obviously throttled, but the snapshots arrive on the
# ack, so there is nothing to gain by going faster.
_SUBSCRIBE_PACE_SEC = 0.05

# Every subscribe is answered at once, so this only covers a slow venue.
_DRAIN_SEC = 15.0

_WS_TIMEOUT_SEC = 20.0


Book = tuple[list, list]


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _parse_side(levels: list) -> list[tuple[float, float]]:
    """This venue's level dialect - ``{"price": ..., "size": ...}`` - parsed for
    ``book_math.measure_book``, which owns the arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _to_float(level.get("price"))
        size = _to_float(level.get("size"))
        if price and size is not None:
            out.append((price, size))
    return out


class DydxBookStream:
    """Cached reader for ``v4_orderbook``, chunked across connections."""

    def __init__(self) -> None:
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="dydx")

    def cached(self) -> dict[str, Book]:
        """What the last read produced, without opening anything."""
        return fresh_or_empty(self._books, self._read_at, venue="dydx")

    async def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        """Every market's book, re-read at most once per TTL."""
        if not tickers:
            return {}
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._books
        chunks = [tickers[i : i + _MAX_SUBSCRIPTIONS] for i in range(0, len(tickers), _MAX_SUBSCRIPTIONS)]
        books: dict[str, Book] = {}
        async with aiohttp.ClientSession() as session:
            for part in await asyncio.gather(*(self._read(session, c) for c in chunks)):
                books.update(part)
        missing = len(tickers) - len(books)
        if missing:
            self._log.info("dydx_books_missing", markets=missing, of=len(tickers), connections=len(chunks))
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _read(self, session: aiohttp.ClientSession, tickers: list[str]) -> dict[str, Book]:
        """One connection, at most ``_MAX_SUBSCRIPTIONS`` markets."""
        books: dict[str, Book] = {}
        complete = asyncio.Event()
        async with session.ws_connect(_WS_URL, heartbeat=None) as ws:
            reader = asyncio.ensure_future(self._collect(ws, books, len(tickers), complete))
            waiter = asyncio.ensure_future(complete.wait())
            try:
                for ticker in tickers:
                    if reader.done():
                        break
                    await ws.send_json({"type": "subscribe", "channel": "v4_orderbook", "id": ticker})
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
        """The subscribe ack carries the snapshot; deltas are ignored."""
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
            if msg.type is not aiohttp.WSMsgType.TEXT:
                raise RuntimeError(f"dydx ws closed: {msg.type}")
            payload = json.loads(msg.data)
            if payload.get("type") == "error":
                raise RuntimeError(f"dydx ws error: {str(payload.get('message'))[:120]}")
            if payload.get("channel") != "v4_orderbook" or payload.get("type") != "subscribed":
                continue
            contents = payload.get("contents") or {}
            ticker = payload.get("id")
            if not ticker:
                continue
            books.setdefault(ticker, (contents.get("bids") or [], contents.get("asks") or []))
            if len(books) >= expected:
                complete.set()

    @staticmethod
    def bid_ask(book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        bids, asks = book
        bid = _to_float(bids[0].get("price")) if bids and isinstance(bids[0], dict) else None
        ask = _to_float(asks[0].get("price")) if asks and isinstance(asks[0], dict) else None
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
