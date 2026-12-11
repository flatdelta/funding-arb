"""Apex order books by REST sweep, and why not by socket."""

from __future__ import annotations

import asyncio

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.book_stream import fresh_or_empty


log = structlog.get_logger()

_REST_URL = "https://omni.apex.exchange/api/v3/depth"

# Published limit is 600 requests per minute per IP and nothing else competes
# for it. Eight a second puts ~182 symbols through in 23s.
_REQUEST_PACE_SEC = 0.12

# The venue's maximum for this endpoint.
_LEVELS = 25


_TIMEOUT_SEC = 15.0

Book = tuple[list, list]


def is_prediction_market(symbol: str) -> bool:
    """Apex's event contracts, which exist on no other venue."""
    return "_" in symbol


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _levels(raw: object) -> list[tuple[float, float]]:
    """``[["63562.9", "0.5"], ...]`` -> ``[(price, size), ...]``."""
    out: list[tuple[float, float]] = []
    for level in raw if isinstance(raw, list) else []:
        if not isinstance(level, list | tuple) or len(level) < 2:
            continue
        price = _to_float(level[0])
        size = _to_float(level[1])
        if price and price > 0 and size is not None:
            out.append((price, size))
    return out


class ApexBookSweep:
    """Cached per-symbol REST sweep of apex order books."""

    def __init__(self) -> None:
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="apex")

    def cached(self) -> dict[str, Book]:
        """What the last sweep produced, without spending a request."""
        return fresh_or_empty(self._books, self._read_at, venue="apex")

    async def snapshot(self, symbols: list[str]) -> dict[str, Book]:
        """Every tradable market's book, re-swept at most once per TTL."""
        if not symbols:
            return {}
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._books
        books: dict[str, Book] = {}
        failures = 0
        empty = 0
        async with aiohttp.ClientSession() as session:
            for symbol in symbols:
                book = await self._one(session, symbol)
                if book is None:
                    failures += 1
                else:
                    books[symbol] = book
                    empty += not (book[0] and book[1])
                await asyncio.sleep(_REQUEST_PACE_SEC)
        if failures or empty:
            # Counted apart on purpose: `missing` is a venue we could not read
            # and `empty` is one we read and found bare.
            self._log.info("apex_books_missing", markets=failures, empty=empty, of=len(symbols))
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _one(self, session: aiohttp.ClientSession, symbol: str) -> Book | None:
        try:
            async with session.get(
                _REST_URL,
                params={"symbol": symbol, "limit": _LEVELS},
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SEC),
            ) as resp:
                payload = await resp.json(content_type=None)
        except Exception as exc:  # pragma: no cover - per-symbol transient guard
            self._log.debug("apex_book_failed", symbol=symbol, error=str(exc)[:120])
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or ("b" not in data and "a" not in data):
            # An error body is a dict too; only a book-shaped reply - the
            # venue's b/a keys present, however bare - is a measurement.
            return None
        # Sorted here rather than trusted: this venue ships bids descending
        # over REST and ascending over its socket.
        bids = sorted(_levels(data.get("b")), key=lambda lvl: -lvl[0])
        asks = sorted(_levels(data.get("a")), key=lambda lvl: lvl[0])
        # An empty book is an ANSWER, not a failure. The venue returns 200 with
        # `b: [], a: []` for 27 of its perps - 1000SHIB, MATIC, KTA, IP - and
        # dropping that alongside a failed request left every one of them
        # "unmeasured", i.e. a leg the depth gate would not judge.
        return (bids, asks)

    @staticmethod
    def bid_ask(book: Book) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the book is not two-sided."""
        bids, asks = book
        if not bids or not asks:
            return 0.0, 0.0
        bid = max(price for price, _size in bids)
        ask = min(price for price, _size in asks)
        return (bid, ask) if ask > bid > 0 else (0.0, 0.0)

    @staticmethod
    def depth_usd(book: Book, depth_range_pct: float) -> float:
        """Resting notional within ``depth_range_pct`` of mid, both sides - the arithmetic lives in
        ``book_math.measure_book``.
        """
        bids, asks = book
        return measure_book(bids, asks, band_pct=depth_range_pct).depth_usd
