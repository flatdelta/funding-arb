"""Pacifica's whole book universe over one socket."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC


log = structlog.get_logger()

_REST_PRICES = "https://api.pacifica.fi/api/v1/info/prices"
_WS_URL = "wss://ws.pacifica.fi/ws"


# 75 subscriptions land in 1.8s at this pace. Slower than the venue needs, fast
# enough to leave the collection cycle alone.
_SUBSCRIBE_PACE_SEC = 0.02

# Once the last subscribe is sent, how long to keep collecting first frames. A
# market that never pushes costs us that market, not the cycle.
_DRAIN_SEC = 12.0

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
    """This venue's level dialect - ``{"p": ..., "a": ...}`` - parsed for ``book_math.measure_book``,
    which owns the arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _to_float(level.get("p"))
        size = _to_float(level.get("a"))
        if price and size is not None:
            out.append((price, size))
    return out


class PacificaBookStream:
    """Cached reader for every market's ``book`` channel."""

    def __init__(self) -> None:
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="pacifica")

    async def snapshot(self) -> dict[str, Book]:
        """Every market's book, re-read at most once per TTL."""
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._books
        books = await self._read()
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _read(self) -> dict[str, Book]:
        async with aiohttp.ClientSession() as session:
            symbols = await self._symbols(session)
            if not symbols:
                return {}
            books: dict[str, Book] = {}
            complete = asyncio.Event()
            async with session.ws_connect(_WS_URL, heartbeat=None) as ws:
                reader = asyncio.ensure_future(self._collect(ws, books, len(symbols), complete))
                waiter = asyncio.ensure_future(complete.wait())
                try:
                    for symbol in symbols:
                        if reader.done():
                            break
                        await ws.send_json(
                            {
                                "method": "subscribe",
                                "params": {"source": "book", "symbol": symbol, "agg_level": 1},
                            }
                        )
                        await asyncio.sleep(_SUBSCRIBE_PACE_SEC)
                    # Whichever comes first: every market reported, the read
                    # died, or the budget ran out.
                    await asyncio.wait({reader, waiter}, timeout=_DRAIN_SEC, return_when=asyncio.FIRST_COMPLETED)
                    if reader.done():
                        reader.result()
                finally:
                    waiter.cancel()
                    reader.cancel()
            missing = len(symbols) - len(books)
            if missing:
                self._log.info("pacifica_books_missing", markets=missing, of=len(symbols))
            return books

    async def _symbols(self, session: aiohttp.ClientSession) -> list[str]:
        """The venue's own market names, which are also its socket symbols."""
        async with session.get(_REST_PRICES) as resp:
            payload = await resp.json(content_type=None)
        rows = payload.get("data") if isinstance(payload, dict) else None
        return [str(r["symbol"]) for r in rows or [] if isinstance(r, dict) and r.get("symbol")]

    @staticmethod
    async def _collect(
        ws: aiohttp.ClientWebSocketResponse,
        books: dict[str, Book],
        expected: int,
        complete: asyncio.Event,
    ) -> None:
        """First frame per market wins; later updates are the same picture."""
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
            if msg.type is not aiohttp.WSMsgType.TEXT:
                raise RuntimeError(f"pacifica ws closed: {msg.type}")
            payload = json.loads(msg.data)
            if payload.get("channel") != "book":
                continue
            data = payload.get("data") or {}
            symbol = data.get("s")
            sides = data.get("l") or []
            if not symbol or len(sides) < 2:
                continue
            books.setdefault(f"{symbol}USDT", (sides[0] or [], sides[1] or []))
            if len(books) >= expected:
                complete.set()

    @staticmethod
    def bid_ask(book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        bids, asks = book
        bid = _to_float(bids[0].get("p")) if bids and isinstance(bids[0], dict) else None
        ask = _to_float(asks[0].get("p")) if asks and isinstance(asks[0], dict) else None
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
