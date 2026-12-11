"""Backpack order books by paced REST sweep, and why not by socket."""

from __future__ import annotations

import asyncio

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.book_stream import fresh_or_empty


log = structlog.get_logger()

_REST_URL = "https://api.backpack.exchange/api/v1/depth"

# Delay between per-market reads. Measured tolerance was ~4/s with no rejection
# and no published ceiling to check it against; this sits under that. 84
# markets take ~25s.
_REQUEST_PACE_SEC = 0.3


_TIMEOUT_SEC = 15.0

Book = tuple[list, list]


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
        if price and price > 0 and size is not None and size > 0:
            out.append((price, size))
    return out


class BackpackBookSweep:
    """Cached per-market REST sweep of backpack order books."""

    def __init__(self) -> None:
        self._books: dict[str, Book] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="backpack")

    def cached(self) -> dict[str, Book]:
        """What the last sweep produced, without spending a request."""
        return fresh_or_empty(self._books, self._read_at, venue="backpack")

    async def snapshot(self, markets: list[str]) -> dict[str, Book]:
        """Every market's book, re-swept at most once per TTL."""
        if not markets:
            return {}
        now = asyncio.get_running_loop().time()
        if self._books and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._books
        books: dict[str, Book] = {}
        failures = 0
        async with aiohttp.ClientSession() as session:
            for market in markets:
                book = await self._one(session, market)
                if book is None:
                    failures += 1
                else:
                    books[market] = book
                await asyncio.sleep(_REQUEST_PACE_SEC)
        if failures:
            self._log.info("backpack_books_missing", markets=failures, of=len(markets))
        if books:
            self._books = books
            self._read_at = now
        return books

    async def _one(self, session: aiohttp.ClientSession, market: str) -> Book | None:
        try:
            async with session.get(
                _REST_URL,
                params={"symbol": market},
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SEC),
            ) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
        except Exception as exc:  # pragma: no cover - per-market transient guard
            self._log.debug("backpack_book_failed", market=market, error=str(exc)[:120])
            return None
        if not isinstance(payload, dict):
            return None
        bids = _levels(payload.get("bids"))
        asks = _levels(payload.get("asks"))
        # A 200 with nothing in it is an answer about the market, not a failed
        # read.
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
        """Resting notional within ``depth_range_pct`` of mid, both sides."""
        bid, ask = BackpackBookSweep.bid_ask(book)
        if not (bid and ask):
            return 0.0
        mid = (bid + ask) / 2
        band = mid * depth_range_pct / 100
        bids, asks = book
        near_bids = sum(p * s for p, s in bids if p >= mid - band)
        near_asks = sum(p * s for p, s in asks if p <= mid + band)
        # Book's level lists are untyped on purpose (venue payload shape); pin
        # the arithmetic back to float for the caller.
        return float(near_bids + near_asks)
