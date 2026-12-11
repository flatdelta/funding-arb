from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from typing import Any, Protocol

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_math import measure_book


log = structlog.get_logger()


# How old a cached sweep may be and still be served to the enrichment pass as a
# measurement.
CACHE_MAX_AGE_SEC = 600.0

# How long one sweep's snapshot serves before it is re-read. Funding, prices
# and liquidity all want the same cycle's books; thirty seconds covers one
# cycle's phases without ever spanning two.
SNAPSHOT_TTL_SEC = 30.0


def fresh_or_empty[T](
    values: dict[str, T],
    read_at: float,
    *,
    venue: str,
    max_age_sec: float = CACHE_MAX_AGE_SEC,
) -> dict[str, T]:
    """The last sweep, but only while it is still of this cycle."""
    if not values:
        return {}
    if (asyncio.get_running_loop().time() - read_at) > max_age_sec:
        log.info("book_cache_stale", venue=venue, entries=len(values))
        return {}
    return values


Book = tuple[list, list]


class BookSource(Protocol):
    """What the liquidity pass needs from a book reader, however it reads."""

    def cached(self) -> dict[str, Book]:
        """The last snapshot, without spending a request."""
        ...

    async def snapshot(self, markets: list[str]) -> dict[str, Book]:
        """Books by the venue's own market id; absent means unmeasured."""
        ...

    def bid_ask(self, book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        ...

    def depth_usd(self, book: Book, depth_range_pct: float) -> float:
        """Resting notional within ``depth_range_pct`` of mid, both sides."""
        ...


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


class BookStream(ABC):
    """One venue's order books, read snapshot-and-close over websockets."""

    # Markets one connection will carry; None means no ceiling.
    max_per_connection: int | None = None

    # Delay between subscribe messages. Zero when markets are named in the URL
    # or a single message carries them all.
    pace_sec: float = 0.0

    # How long to keep collecting after the last subscribe is sent.
    drain_sec: float = 15.0

    # How long a snapshot serves before it is re-read.
    ttl_sec: float = SNAPSHOT_TTL_SEC

    # How old the cache may be and still be served to the enrichment pass as a
    # measurement.
    cache_max_age_sec: float = 600.0

    # Guard against a socket that talks but never sends a book.
    timeout_sec: float = 25.0

    # Some venues close a connection that has not spoken recently. The reads
    # here are seconds long, so this looked unnecessary until a dozen of them
    # ran at once and bybit - which asks for a ping every 20s - started
    # dropping mid-read under the loop's own contention.
    ping_interval_sec: float = 0.0
    # A dict is sent as JSON, a string as-is - bitget's ping is the bare word
    # ``ping``.
    ping_message: dict | str | None = None

    def __init__(self, venue: str) -> None:
        self.venue = venue
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange=venue)

    # venue hooks

    @abstractmethod
    async def url_for(self, markets: list[str]) -> str:
        """Where to connect for this set of markets."""

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        """What to send once connected. Empty when the URL says it all."""
        return []

    @abstractmethod
    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        """``(market, bids, asks)`` from one frame, or None to ignore it."""

    def decode(self, msg: aiohttp.WSMessage) -> dict | None:
        """One frame as an object, or None to skip it."""
        if msg.type is not aiohttp.WSMsgType.TEXT:
            raise RuntimeError(f"{self.venue} ws closed: {msg.type}")
        return json.loads(msg.data)  # type: ignore[no-any-return]

    async def on_frame(self, ws: aiohttp.ClientWebSocketResponse, frame: dict) -> None:
        """Answer anything the venue needs answering - a ping, usually."""
        return None

    def level(self, raw: Any) -> tuple[float, float] | None:
        """``(price, size)`` from one book level. Arrays by default."""
        if not isinstance(raw, list | tuple) or len(raw) < 2:
            return None
        price = _to_float(raw[0])
        size = _to_float(raw[1])
        return (price, size) if price and price > 0 and size is not None else None

    def chunks(self, markets: list[str]) -> list[list[str]]:
        """Split the universe across connections."""
        if self.max_per_connection is None:
            return [markets]
        step = self.max_per_connection
        return [markets[i : i + step] for i in range(0, len(markets), step)]

    # reading

    def cached(self) -> dict[str, Book]:
        """What the last read produced, while it is still of this cycle."""
        return fresh_or_empty(self._books, self._read_at, venue=self.venue, max_age_sec=self.cache_max_age_sec)

    async def snapshot(self, markets: list[str]) -> dict[str, Book]:
        """Every market's book, re-read at most once per TTL."""
        if not markets:
            return {}
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < self.ttl_sec:
            return self._books
        parts = self.chunks(markets)
        books: dict[str, Book] = {}
        async with aiohttp.ClientSession() as session:
            for part in await asyncio.gather(*(self._read_once_more(session, c) for c in parts)):
                books.update(part)
        missing = len(markets) - len(books)
        if missing:
            self._log.info("books_missing", markets=missing, of=len(markets), connections=len(parts))
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _read_once_more(self, session: aiohttp.ClientSession, markets: list[str]) -> dict[str, Book]:
        """One retry, because the failures seen are not the venue's fault."""
        books: dict[str, Book] = {}
        try:
            await self._read(session, markets, books)
            return books
        except Exception as exc:
            remaining = [m for m in markets if m not in books]
            self._log.info(
                "book_read_retry",
                markets=len(remaining),
                of=len(markets),
                kept=len(books),
                error=str(exc)[:120],
            )
            if not remaining:
                return books
            try:
                await self._read(session, remaining, books)
            except Exception:
                # Only a read that produced NOTHING is a failed read. A partial
                # one is data, and the caller marks the rest unmeasured on its
                # own.
                if not books:
                    raise
            return books

    async def _read(self, session: aiohttp.ClientSession, markets: list[str], books: dict[str, Book]) -> None:
        """Fill ``books`` from one connection. The caller owns the dict, so what arrived before a drop
        survives the exception.
        """
        complete = asyncio.Event()
        # What counts as "done" is the total the caller wants, not this
        # connection's share: on a retry ``books`` already holds what the
        # dropped attempt delivered, and a target of len(markets) would be met
        # before the first new frame arrived.
        target = len(books) + len(markets)
        async with session.ws_connect(await self.url_for(markets), heartbeat=None) as ws:
            reader = asyncio.ensure_future(self._collect(ws, books, target, complete))
            waiter = asyncio.ensure_future(complete.wait())
            beat = asyncio.ensure_future(self._heartbeat(ws))
            try:
                for message in self.subscribe_messages(markets):
                    if reader.done():
                        break
                    await ws.send_json(message)
                    if self.pace_sec:
                        await asyncio.sleep(self.pace_sec)
                await asyncio.wait({reader, waiter}, timeout=self.drain_sec, return_when=asyncio.FIRST_COMPLETED)
                if reader.done():
                    reader.result()
            finally:
                beat.cancel()
                waiter.cancel()
                reader.cancel()

    async def _heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Keep a connection alive that the venue would otherwise close."""
        if not (self.ping_interval_sec and self.ping_message):
            return
        while True:
            await asyncio.sleep(self.ping_interval_sec)
            if isinstance(self.ping_message, str):
                await ws.send_str(self.ping_message)
            else:
                await ws.send_json(self.ping_message)

    async def _collect(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        books: dict[str, Book],
        expected: int,
        complete: asyncio.Event,
    ) -> None:
        """First book per market wins; later frames say the same thing."""
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=self.timeout_sec)
            frame = self.decode(msg)
            if frame is None:
                continue
            await self.on_frame(ws, frame)
            parsed = self.parse(frame)
            if parsed is None:
                continue
            market, bids, asks = parsed
            books.setdefault(market, (bids, asks))
            if len(books) >= expected:
                complete.set()

    # measuring

    def bid_ask(self, book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        bids = [lvl for raw in book[0] if (lvl := self.level(raw))]
        asks = [lvl for raw in book[1] if (lvl := self.level(raw))]
        if not bids or not asks:
            return 0.0, 0.0
        bid = max(price for price, _size in bids)
        ask = min(price for price, _size in asks)
        return (bid, ask) if ask > bid > 0 else (0.0, 0.0)

    def depth_usd(self, book: Book, depth_range_pct: float) -> float:
        """Resting notional within ``depth_range_pct`` of mid, both sides."""
        bids = [lvl for raw in book[0] if (lvl := self.level(raw))]
        asks = [lvl for raw in book[1] if (lvl := self.level(raw))]
        return measure_book(bids, asks, band_pct=depth_range_pct).depth_usd
