"""dYdX v4 native API adapter."""

from __future__ import annotations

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
from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.dydx_books import DydxBookStream


log = structlog.get_logger()

_INDEXER_BASE = "https://indexer.dydx.trade/v4"


def _norm_symbol(ticker: str) -> str:
    """``BTC-USD`` -> ``BTCUSDT`` (canonical CSV symbol with USDT suffix)."""
    base = ticker.split("-")[0]
    return f"{base}USDT"


def _to_float(value: object) -> float | None:
    """Parse a CCXT/JSON string-or-number to float; None on missing/garbage."""
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


class DydxSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    # Window used when depth is measured during the BULK pass; the enrichment
    # pass receives it as an argument. Set by the factory from settings so the
    # two cannot drift apart.
    depth_range_pct: float = 1.0

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._log = log.bind(exchange="dydx")
        self._books = DydxBookStream()

    @property
    def exchange_name(self) -> str:
        return "dydx"

    # lifecycle

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        self._log.info("dydx_connected")

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._log.info("dydx_disconnected")

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        markets = await self._markets()
        records: list[FundingRateRecord] = []
        for ticker, m in markets.items():
            if m.get("status") != "ACTIVE":
                continue
            rate = _to_float(m.get("nextFundingRate"))
            if rate is None:
                continue
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(ticker),
                    exchange="dydx",
                    rate=rate,
                    rate_8h=rate * 8,  # nextFundingRate is hourly
                    interval_hours=1,
                    predicted_rate=None,
                )
            )
        return records

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        markets = await self._markets()
        records: list[PriceRecord] = []
        for ticker, m in markets.items():
            if m.get("status") != "ACTIVE":
                continue
            price = _to_float(m.get("oraclePrice"))
            if price and price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=_norm_symbol(ticker),
                        exchange="dydx",
                        price=price,
                    )
                )
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Open interest from the markets endpoint (base tokens x oracle price), quotes and depth from
        the order-book sockets.
        """
        markets = await self._markets()
        active = [t for t, m in markets.items() if m.get("status") == "ACTIVE"]
        books = await self._book_snapshot(active)
        records: list[LiquidityRecord] = []
        for ticker in active:
            m = markets[ticker]
            price = _to_float(m.get("oraclePrice")) or 0.0
            oi_base = _to_float(m.get("openInterest")) or 0.0
            oi_usd = oi_base * price if price > 0 else 0.0
            book = books.get(ticker)
            bid, ask = DydxBookStream.bid_ask(book) if book else (0.0, 0.0)
            mid = (bid + ask) / 2
            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(ticker),
                    exchange="dydx",
                    oi_usd=oi_usd,
                    bid_ask_pct=((ask - bid) / mid * 100) if mid > 0 else 0.0,
                    depth_usd=(DydxBookStream.depth_usd(book, self.depth_range_pct) if book else 0.0),
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book" if book else "",
                )
            )
        return records

    async def _book_snapshot(self, tickers: list[str]) -> dict[str, tuple[list, list]]:
        try:
            return await self._books.snapshot(tickers)
        except Exception as exc:
            # Degrade to an OI-only picture rather than report a venue whose
            # markets have no books.
            self._log.warning("dydx_books_failed", error=str(exc)[:200])
            return {}

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        assert self._session is not None, "call connect() first"
        ticker = f"{symbol.replace('USDT', '')}-USD"
        book = self._books.cached().get(ticker)
        if book:
            bid, ask = DydxBookStream.bid_ask(book)
            if bid and ask:
                mid = (bid + ask) / 2
                return LiquidityRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange="dydx",
                    oi_usd=0.0,
                    bid_ask_pct=(ask - bid) / mid * 100,
                    depth_usd=DydxBookStream.depth_usd(book, depth_range_pct),
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book",
                )
        try:
            async with self._session.get(f"{_INDEXER_BASE}/orderbooks/perpetualMarket/{ticker}") as resp:
                book = await resp.json()
            if not isinstance(book, dict) or ("bids" not in book and "asks" not in book):
                # An error body ({"errors": ...}) is a dict too; only a
                # book-shaped reply counts as a measurement.
                return None
            m = measure_book(
                [(float(b["price"]), float(b["size"])) for b in book.get("bids") or [] if isinstance(b, dict)],
                [(float(a["price"]), float(a["size"])) for a in book.get("asks") or [] if isinstance(a, dict)],
                band_pct=depth_range_pct,
            )

            return LiquidityRecord(
                timestamp=timestamp,
                symbol=symbol,
                exchange="dydx",
                oi_usd=0.0,
                bid_ask_pct=m.bid_ask_pct,
                depth_usd=m.depth_usd,
                best_bid=m.best_bid,
                best_ask=m.best_ask,
                depth_basis="book",
            )
        except Exception as exc:
            # Raise so the collector's ErrorCounters counts it (see
            # ccxt_cex_source for rationale); "no data" paths return None above.
            self._log.warning("dydx_orderbook_failed", symbol=symbol, error=str(exc))
            raise

    # transport

    async def _markets(self) -> dict:
        """GET the bulk perpetual-markets map. Returns {} on a malformed body."""
        assert self._session is not None, "call connect() first"
        async with self._session.get(f"{_INDEXER_BASE}/perpetualMarkets") as resp:
            data = await resp.json()
        if not isinstance(data, dict):
            return {}
        markets = data.get("markets")
        return markets if isinstance(markets, dict) else {}
