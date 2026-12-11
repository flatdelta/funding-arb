"""Extended Exchange (X10) native API adapter."""

from __future__ import annotations

import asyncio
from datetime import datetime

import aiohttp
import structlog

from data_daemon.domain.models import FundingRateRecord, LiquidityRecord, PriceRecord
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    LiquiditySource,
    PriceSource,
)
from data_daemon.infrastructure.exchanges.book_math import BookMeasure, measure_book


log = structlog.get_logger()

_BASE_URL = "https://api.starknet.extended.exchange/api/v1"

# Aggregate request rate for the bulk book sweep.
#
# This is a floor on the interval BETWEEN sends, which a sleep after each reply
# can never be: that bounds the gap once a reply is already in hand, so the
# achieved rate is 1/(latency + pace) and the venue's response time, not its
# tolerance, sets the pace.
_BOOK_RATE_PER_SEC = 4.0

# In-flight cap for the sweep. The rate limiter above sets the pace; this only
# stops a latency spike from opening an unbounded number of sockets at once.
_BOOK_CONCURRENCY = 16

# Ceiling on any one request to this venue, so a single hung read cannot stall
# the daemon's hourly phase. Measured shapes it has to clear: the 866 KB bulk
# markets payload lands in ~3.3s and the heaviest book (BTC-USD, ~3.8k levels a
# side) in ~1s.
_REQUEST_TIMEOUT_SEC = 20.0


class _RatePacer:
    """An aggregate send rate shared by concurrent readers."""

    def __init__(self, rate_per_sec: float) -> None:
        self._interval = 1.0 / rate_per_sec
        self._next_slot = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        loop = asyncio.get_running_loop()
        async with self._lock:
            now = loop.time()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        delay = slot - now
        if delay > 0:
            await asyncio.sleep(delay)


def _norm_symbol(name: str) -> str:
    """``BTC-USD`` -> ``BTCUSDT`` (canonical CSV symbol with USDT suffix)."""
    base = name.split("-")[0]
    return f"{base}USDT"


def _to_float(value: object) -> float | None:
    """Parse a JSON string-or-number to float; None on missing/garbage."""
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _parse_levels(levels: list | None) -> list[tuple[float, float]]:
    """This venue's level dialect - ``{"price": ..., "qty": ...}`` - parsed for ``measure_book``, which
    owns the arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _to_float(level.get("price"))
        size = _to_float(level.get("qty"))
        if price and size is not None:
            out.append((price, size))
    return out


class ExtendedSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    # Window for depth measured during the BULK pass. Only sources that measure
    # it there use this (dydx, pacifica); the enrichment pass gets it as an
    # argument.
    depth_range_pct: float = 1.0

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._log = log.bind(exchange="extended")
        # canonical symbol -> the venue's market name, filled from bulk
        self._market_names: dict[str, str] = {}

    @property
    def exchange_name(self) -> str:
        return "extended"

    # lifecycle

    async def connect(self) -> None:
        # Timeout lives on the session rather than the call site so every
        # request to this venue carries it, the bulk payload included.
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SEC))
        self._log.info("extended_connected")

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._log.info("extended_disconnected")

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        records: list[FundingRateRecord] = []
        for name, stats in await self._perp_stats():
            rate = _to_float(stats.get("fundingRate"))
            if rate is None:
                continue
            # predicted_rate stays None: the mark/index premium is not a funding
            # forecast (same reasoning as hyperliquid_source). We trade on the
            # CURRENT rate; `nextFundingRate` here is an epoch, not a rate.
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(name),
                    exchange="extended",
                    rate=rate,
                    rate_8h=rate * 8,  # fundingRate is hourly
                    interval_hours=1,
                    predicted_rate=None,
                )
            )
        return records

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        records: list[PriceRecord] = []
        for name, stats in await self._perp_stats():
            price = _to_float(stats.get("markPrice")) or _to_float(stats.get("lastPrice"))
            if price and price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=_norm_symbol(name),
                        exchange="extended",
                        price=price,
                    )
                )
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk liquidity, with the book asked for per market rather than the bulk quote believed."""
        stats = await self._perp_stats()
        books = await self._sweep_books([name for name, _ in stats])
        records: list[LiquidityRecord] = []
        unread = 0
        bare = 0
        for name, market_stats in stats:
            m = books.get(name)
            if m is None:
                # The read itself failed - that is absence. A market that
                # answered, even with nothing in it, gets a measured row.
                unread += 1
                continue
            bare += not m.two_sided
            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(name),
                    exchange="extended",
                    oi_usd=_to_float(market_stats.get("openInterest")) or 0.0,
                    bid_ask_pct=m.bid_ask_pct,
                    depth_usd=m.depth_usd,
                    best_bid=m.best_bid,
                    best_ask=m.best_ask,
                    depth_basis="book",
                )
            )
        if unread or bare:
            self._log.info("extended_books", unread=unread, bare=bare, of=len(stats))
        return records

    async def _sweep_books(self, markets: list[str]) -> dict[str, BookMeasure]:
        """``{market: BookMeasure}`` for every market that answered."""
        pacer = _RatePacer(_BOOK_RATE_PER_SEC)
        in_flight = asyncio.Semaphore(_BOOK_CONCURRENCY)
        out: dict[str, BookMeasure] = {}

        async def read(market: str) -> None:
            await pacer.wait()
            async with in_flight:
                try:
                    book = await self._orderbook(market)
                except Exception as exc:  # pragma: no cover - per-symbol transient guard
                    self._log.debug("extended_book_failed", market=market, error=str(exc)[:120])
                    return
            if book is None:
                return
            out[market] = measure_book(
                _parse_levels(book.get("bid")),
                _parse_levels(book.get("ask")),
                band_pct=self.depth_range_pct,
            )

        await asyncio.gather(*(read(market) for market in markets))
        return out

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Resting notional within ``depth_range_pct`` of mid, from the book."""
        market = await self._market_name(symbol)
        if market is None:
            return None
        try:
            book = await self._orderbook(market)
        except Exception as exc:  # pragma: no cover - per-call transient guard
            # Raise so the collector's ErrorCounters sees it; a book that is
            # genuinely one-sided returns None below instead.
            self._log.warning("extended_orderbook_failed", symbol=symbol, error=str(exc)[:200])
            raise
        if book is None:
            # Not book-shaped (error body) - a failed read, unmeasured.
            return None
        m = measure_book(
            _parse_levels(book.get("bid")),
            _parse_levels(book.get("ask")),
            band_pct=depth_range_pct,
        )
        # An empty or one-sided book is an ANSWER - depth 0, measured.
        if not m.two_sided:
            self._log.info(
                "extended_book_one_sided",
                symbol=symbol,
                bids=len(book.get("bid") or []),
                asks=len(book.get("ask") or []),
            )
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange="extended",
            # Bulk carries real open interest and the collector keeps it when
            # it merges this row in.
            oi_usd=0.0,
            bid_ask_pct=m.bid_ask_pct,
            depth_usd=m.depth_usd,
            best_bid=m.best_bid,
            best_ask=m.best_ask,
            depth_basis="book",
        )

    # transport

    async def _perp_stats(self) -> list[tuple[str, dict]]:
        """GET the bulk markets payload; yield (name, marketStats) for each ACTIVE PERPETUAL. Returns
        [] on a malformed body.
        """
        assert self._session is not None, "call connect() first"
        async with self._session.get(f"{_BASE_URL}/info/markets") as resp:
            data = await resp.json()
        if not isinstance(data, dict):
            return []
        out: list[tuple[str, dict]] = []
        for market in data.get("data") or []:
            if market.get("type") != "PERPETUAL" or market.get("status") != "ACTIVE":
                continue
            name = market.get("name")
            stats = market.get("marketStats")
            if isinstance(name, str) and isinstance(stats, dict):
                out.append((name, stats))
        self._market_names = {_norm_symbol(name): name for name, _stats in out}
        return out

    async def _market_name(self, symbol: str) -> str | None:
        """``BTCUSDT`` -> ``BTC-USD``, the venue's own spelling."""
        if not self._market_names:
            await self._perp_stats()
        return self._market_names.get(symbol)

    async def _orderbook(self, market: str) -> dict | None:
        """Full book for one market as ``{bid: [...], ask: [...]}``, or ``None`` when the read failed."""
        assert self._session is not None, "call connect() first"
        async with self._session.get(f"{_BASE_URL}/info/markets/{market}/orderbook") as resp:
            payload = await resp.json()
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        if isinstance(data, dict) and ("bid" in data or "ask" in data):
            return data
        if "data" not in payload and payload.get("status") == "OK":
            return {"bid": [], "ask": []}
        return None
