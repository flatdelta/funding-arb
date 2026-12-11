"""Base CCXT DEX adapter."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

import structlog

from data_daemon.domain.models import (
    FundingRateRecord,
    LiquidityRecord,
    PriceRecord,
)
from data_daemon.domain.models import (
    ms_to_datetime as _ms_to_datetime,
)
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    LiquiditySource,
    PriceSource,
)
from data_daemon.infrastructure.exchanges.apex_books import ApexBookSweep, is_prediction_market
from data_daemon.infrastructure.exchanges.binance_style_books import BinanceStyleBookStream
from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.contract_units import contract_size as _contract_size
from data_daemon.infrastructure.exchanges.dydx_source import DydxSource
from data_daemon.infrastructure.exchanges.edgex_source import EdgexSource
from data_daemon.infrastructure.exchanges.extended_source import ExtendedSource
from data_daemon.infrastructure.exchanges.hyperliquid_source import HyperliquidSource
from data_daemon.infrastructure.exchanges.lighter_books import LighterBookStream
from data_daemon.infrastructure.exchanges.lighter_stats import LighterMarketStats
from data_daemon.infrastructure.exchanges.open_interest_sweep import OpenInterestSweep
from data_daemon.infrastructure.exchanges.pacifica_book import PacificaBookStream


log = structlog.get_logger()

_ASTER_API_BASE = "https://fapi.asterdex.com"


def _parse_coin(ccxt_symbol: str) -> str | None:
    """``ETH/USDT:USDT`` -> ``ETH``. Returns None for USD-indexed."""
    coin = ccxt_symbol.split("/")[0] if "/" in ccxt_symbol else ccxt_symbol.replace("USDT", "")
    if coin.endswith("USD"):
        return None
    return coin


def _parse_ob_levels(levels: list) -> list[tuple[float, float]]:
    """Parse orderbook levels - handles [price, qty] and [price, qty, count]."""
    return [(float(lv[0]), float(lv[1])) for lv in levels if len(lv) >= 2]


class CcxtDexSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    """Base CCXT DEX data source. One instance per exchange."""

    # Window used when a source measures depth during the BULK pass; the
    # enrichment pass receives it as an argument instead. Set by the factory
    # from settings so the two cannot drift apart.
    depth_range_pct: float = 1.0

    def __init__(self, name: str) -> None:
        self._name = name
        self._exchange: Any = None
        self._log = log.bind(exchange=name)

    @property
    def exchange_name(self) -> str:
        return self._name

    # ====================================================== lifecycle

    def last_response_headers(self) -> dict | None:
        """The venue's most recent response headers, for the rate-budget board. ccxt keeps them on the
        client; venues with no ccxt client underneath return None and stay unmetered.
        """
        return getattr(self._exchange, "last_response_headers", None) or None

    async def connect(self) -> None:
        import ccxt.async_support as ccxt_async

        klass = getattr(ccxt_async, self._name, None)
        if klass is None:
            msg = f"CCXT has no exchange '{self._name}'"
            raise ValueError(msg)
        self._exchange = klass({"options": {"defaultType": "swap"}})
        await self._exchange.load_markets()
        n = sum(1 for m in self._exchange.markets.values() if m.get("swap") and m.get("linear"))
        self._log.info("dex_connected", markets=n)

    async def close(self) -> None:
        if self._exchange:
            await self._exchange.close()
            self._log.info("dex_disconnected")

    async def _reload_markets(self) -> None:
        """Refresh the ccxt markets cache so mid-run listings become visible."""
        try:
            await self._exchange.load_markets(reload=True)
        except Exception as exc:
            self._log.warning("markets_reload_failed", error=str(exc))

    # ====================================================== funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        await self._pre_fetch_hook()
        raw = await self._exchange.fetch_funding_rates()
        records: list[FundingRateRecord] = []

        for ccxt_symbol, data in raw.items():
            rate = data.get("fundingRate")
            if rate is None:
                continue
            coin = _parse_coin(ccxt_symbol)
            if coin is None:
                continue
            norm = f"{coin}USDT"

            rate_8h, interval = self._normalize_funding_rate(rate, ccxt_symbol, data)

            # predicted_rate stays None: the mark/index premium is not a funding
            # forecast (same reasoning as hyperliquid_source). We trade on the
            # CURRENT rate; no venue here exposes a genuine predicted next-rate.
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self._name,
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    # extension points (override in subclasses)

    def _normalize_funding_rate(
        self,
        rate: float,
        ccxt_symbol: str,
        data: dict,
    ) -> tuple[float, int]:
        """Default: parse interval from ``data["interval"]`` string, normalise rate to 8h."""
        interval = self._parse_interval(data.get("interval"))
        rate_8h = rate * (8 / interval) if interval > 0 else rate
        return rate_8h, interval

    async def _pre_fetch_hook(self) -> None:
        """Override for exchange-specific setup before rate collection."""

    # ====================================================== prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        await self._reload_markets()
        tickers = await self._exchange.fetch_tickers()
        records: list[PriceRecord] = []
        for ccxt_symbol, ticker in tickers.items():
            coin = _parse_coin(ccxt_symbol)
            if coin is None:
                continue
            price = ticker.get("last")
            if price is None:
                bid = ticker.get("bid", 0) or 0
                ask = ticker.get("ask", 0) or 0
                price = (bid + ask) / 2 if bid > 0 and ask > 0 else 0
            if price and price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=f"{coin}USDT",
                        exchange=self._name,
                        price=price,
                        price_time=_ms_to_datetime(ticker.get("timestamp")),
                    )
                )
        return records

    # ====================================================== liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk liquidity. Subclasses override hooks for exchange-specific APIs."""
        bid_ask = await self._fetch_bulk_bid_ask()
        oi_map = await self._fetch_bulk_oi()

        all_syms = set(bid_ask.keys()) | set(oi_map.keys())
        records: list[LiquidityRecord] = []

        for norm in all_syms:
            bid, ask = bid_ask.get(norm, (0.0, 0.0))
            mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
            bid_ask_pct = ((ask - bid) / mid * 100) if mid > 0 else 0.0
            oi_usd = oi_map.get(norm, 0.0)

            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self._name,
                    oi_usd=oi_usd,
                    bid_ask_pct=bid_ask_pct,
                    depth_usd=0.0,
                    best_bid=bid,
                    best_ask=ask,
                )
            )
        return records

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Override per exchange. Returns {norm_symbol: (bid, ask)}."""
        return {}

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Override per exchange. Returns {norm_symbol: oi_usd}."""
        return {}

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        ccxt_sym = self._find_ccxt_symbol(symbol)
        if ccxt_sym is None:
            return None
        try:
            ob = await self._exchange.fetch_order_book(ccxt_sym, limit=20)
            m = measure_book(
                _parse_ob_levels(ob.get("bids", [])),
                _parse_ob_levels(ob.get("asks", [])),
                band_pct=depth_range_pct,
                contract_size=_contract_size(self._exchange, ccxt_sym),
            )

            # An empty or one-sided book is an ANSWER - depth 0, measured - not
            # a failed read.
            oi_usd = await self._fetch_single_oi(symbol) if m.two_sided else 0.0

            return LiquidityRecord(
                timestamp=timestamp,
                symbol=symbol,
                exchange=self._name,
                oi_usd=oi_usd,
                bid_ask_pct=m.bid_ask_pct,
                depth_usd=m.depth_usd,
                best_bid=m.best_bid,
                best_ask=m.best_ask,
                depth_basis="rest",
            )
        except Exception as exc:
            # Raise so the collector's ErrorCounters counts it (see
            # ccxt_cex_source for the full rationale). Legit "no data" paths
            # above still return None; only genuine errors raise.
            self._log.warning("orderbook_fetch_failed", symbol=symbol, error=str(exc))
            raise

    async def _fetch_single_oi(self, norm_symbol: str) -> float:
        """Per-symbol OI for enrichment. Override for exchange-specific APIs."""
        return 0.0

    # ====================================================== helpers

    def _find_ccxt_symbol(self, norm_symbol: str) -> str | None:
        coin = norm_symbol.replace("USDT", "")
        if self._exchange and self._exchange.markets:
            for s, m in self._exchange.markets.items():
                if (
                    m.get("base") == coin
                    and m.get("quote") in ("USDT", "USDC", "USD")
                    and m.get("swap")
                    and m.get("linear")
                ):
                    return str(s)
        return None

    @staticmethod
    def _parse_interval(raw: Any) -> int:
        if raw is None:
            return 8
        if isinstance(raw, (int, float)):
            return int(raw)
        if isinstance(raw, str):
            try:
                return int(raw.replace("h", ""))
            except ValueError:
                return 8
        return 8


# Concrete subclasses for DEXes with non-standard behaviour. Each overrides
# only what differs from the base flow.


class LighterDexSource(CcxtDexSource):
    """Lighter: CCXT returns 8h-equivalent rate; actual payment is hourly."""

    def __init__(self, name: str = "lighter") -> None:
        super().__init__(name)
        # Per-tick cache populated by ``_fetch_bulk_oi`` and read by
        # ``_fetch_single_oi`` during enrichment.
        self._bulk_oi_cache: dict[str, float] = {}
        self._stats = LighterMarketStats()
        self._books = LighterBookStream()

    def _normalize_funding_rate(self, rate: float, ccxt_symbol: str, data: dict) -> tuple[float, int]:
        return rate, 1

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Bid and ask for every market, from one socket frame."""
        try:
            rows = await self._stats.snapshot()
        except Exception as exc:
            # Degrade to the REST-only picture rather than report an empty
            # venue: OI below still has its own path.
            self._log.warning("lighter_market_stats_failed", error=str(exc)[:200])
            return {}
        return {symbol: LighterMarketStats.bid_ask(row) for symbol, row in rows.items()}

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Open interest in USD, from the same socket frame."""
        result: dict[str, float] = {}
        try:
            rows = await self._stats.snapshot()
            result = {s: LighterMarketStats.open_interest_usd(r) for s, r in rows.items()}
            result = {s: oi for s, oi in result.items() if oi > 0}
        except Exception as exc:
            self._log.warning("lighter_market_stats_failed", error=str(exc)[:200])
        if not result:
            result = await self._fetch_bulk_oi_via_rest()
        self._bulk_oi_cache = result
        return result

    async def _fetch_bulk_oi_via_rest(self) -> dict[str, float]:
        """Lighter: info.open_interest in tickers (base tokens x last price)."""
        result: dict[str, float] = {}
        try:
            tickers = await self._exchange.fetch_tickers()
            for ccxt_symbol, ticker in tickers.items():
                coin = _parse_coin(ccxt_symbol)
                if coin is None:
                    continue
                info = ticker.get("info", {})
                oi_base = float(info.get("open_interest", 0) or 0)
                price = float(ticker.get("last", 0) or 0)
                if oi_base > 0 and price > 0:
                    result[f"{coin}USDT"] = oi_base * price
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result

    async def _fetch_single_oi(self, norm_symbol: str) -> float:
        """Reuse bulk-OI from this tick. Returns 0 on cold start."""
        return self._bulk_oi_cache.get(norm_symbol, 0.0)

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk records carry depth as well as quotes."""
        records = await super().fetch_liquidity(timestamp)
        # The stats frame is how a market id is known at all, and a socket that
        # just failed for quotes will fail for this too; depth is simply absent
        # then, rather than taking the venue down with it.
        try:
            rows = await self._stats.snapshot() if records else {}
        except Exception as exc:
            self._log.warning("lighter_market_stats_failed", error=str(exc)[:200])
            return records
        by_id = {str(r["market_id"]): sym for sym, r in rows.items() if r.get("market_id") is not None}
        books = await self._book_snapshot(sorted(by_id))
        depth = {
            by_id[mid]: self._books.depth_usd(book, self.depth_range_pct)
            for mid, book in books.items()
            if mid in by_id
        }
        return [
            replace(record, depth_usd=value, depth_basis="book")
            if (value := depth.get(record.symbol)) is not None
            else record
            for record in records
        ]

    async def _book_snapshot(self, market_ids: list[str]) -> dict[str, tuple[list, list]]:
        try:
            return await self._books.snapshot(market_ids)
        except Exception as exc:
            self._log.warning("lighter_books_failed", error=str(exc)[:200])
            return {}


class PacificaDexSource(CcxtDexSource):
    """Pacifica (Solana order-book perp DEX): hourly funding."""

    def __init__(self, name: str = "pacifica") -> None:
        super().__init__(name)
        self._bulk_oi_cache: dict[str, float] = {}
        self._books = PacificaBookStream()

    async def _book_snapshot(self) -> dict[str, tuple[list, list]]:
        """Shared by the bulk pass and enrichment; one read per cycle."""
        try:
            return await self._books.snapshot()
        except Exception as exc:
            # Degrade to an OI-only picture rather than report an empty venue -
            # the same choice lighter makes.
            self._log.warning("pacifica_books_failed", error=str(exc)[:200])
            return {}

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        books = await self._book_snapshot()
        return {symbol: PacificaBookStream.bid_ask(book) for symbol, book in books.items()}

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk records carry real depth here, not a zero placeholder."""
        records = await super().fetch_liquidity(timestamp)
        books = await self._book_snapshot()
        return [
            replace(record, depth_usd=PacificaBookStream.depth_usd(book, self.depth_range_pct), depth_basis="book")
            if (book := books.get(record.symbol))
            else record
            for record in records
        ]

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Served from the cycle's snapshot - enrichment costs nothing here."""
        books = await self._book_snapshot()
        book = books.get(symbol)
        if book is None:
            return None
        bid, ask = PacificaBookStream.bid_ask(book)
        if not (bid and ask):
            return None
        mid = (bid + ask) / 2
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange=self._name,
            oi_usd=await self._fetch_single_oi(symbol),
            bid_ask_pct=(ask - bid) / mid * 100,
            depth_usd=PacificaBookStream.depth_usd(book, depth_range_pct),
            best_bid=bid,
            best_ask=ask,
            depth_basis="book",
        )

    def _normalize_funding_rate(self, rate: float, ccxt_symbol: str, data: dict) -> tuple[float, int]:
        return rate * 8, 1

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Pacifica: info.open_interest (base tokens) x last price."""
        result: dict[str, float] = {}
        try:
            tickers = await self._exchange.fetch_tickers()
            for ccxt_symbol, ticker in tickers.items():
                coin = _parse_coin(ccxt_symbol)
                if coin is None:
                    continue
                info = ticker.get("info", {})
                oi_base = float(info.get("open_interest", 0) or 0)
                price = float(ticker.get("last", 0) or 0)
                if oi_base > 0 and price > 0:
                    result[f"{coin}USDT"] = oi_base * price
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        self._bulk_oi_cache = result
        return result

    async def _fetch_single_oi(self, norm_symbol: str) -> float:
        """Reuse bulk-OI from this tick. Returns 0 on cold start."""
        return self._bulk_oi_cache.get(norm_symbol, 0.0)


class AsterDexSource(CcxtDexSource):
    """Aster: per-token intervals via separate ``fetch_funding_intervals()``."""

    def __init__(self, name: str = "aster") -> None:
        super().__init__(name)
        self._aster_intervals: dict[str, str] = {}
        self._books = BinanceStyleBookStream("aster", "wss://fstream.asterdex.com/stream?streams=")
        self._oi = OpenInterestSweep("aster", f"{_ASTER_API_BASE}/fapi/v1/openInterest", unit="base")
        # This cycle's bulk quotes, kept so per-symbol OI can be priced without
        # asking the venue again.
        self._bulk_quotes: dict[str, tuple[float, float]] = {}

    async def _pre_fetch_hook(self) -> None:
        try:
            raw = await self._exchange.fetch_funding_intervals()
            self._aster_intervals = {sym: d["interval"] for sym, d in raw.items()}
        except Exception as exc:
            self._log.warning("aster_intervals_failed", error=str(exc))

    def _normalize_funding_rate(self, rate: float, ccxt_symbol: str, data: dict) -> tuple[float, int]:
        interval = self._parse_interval(self._aster_intervals.get(ccxt_symbol))
        rate_8h = rate * (8 / interval) if interval > 0 else rate
        return rate_8h, interval

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Aster: raw HTTP to /fapi/v1/ticker/bookTicker (bulk, ~356 symbols)."""
        import aiohttp

        result: dict[str, tuple[float, float]] = {}
        url = f"{_ASTER_API_BASE}/fapi/v1/ticker/bookTicker"
        try:
            async with aiohttp.ClientSession() as session, session.get(url) as resp:
                data = await resp.json()
                for item in data:
                    sym = item.get("symbol", "")
                    if not sym.endswith("USDT"):
                        continue
                    bid = float(item.get("bidPrice", 0) or 0)
                    ask = float(item.get("askPrice", 0) or 0)
                    if bid > 0 and ask > 0:
                        result[sym] = (bid, ask)
        except Exception as exc:
            self._log.warning("aster_book_ticker_failed", error=str(exc))
        self._bulk_quotes = result
        return result

    async def _book_snapshot(self, symbols: list[str]) -> dict[str, tuple[list, list]]:
        try:
            return await self._books.snapshot(symbols)
        except Exception as exc:
            # Degrade to quotes-only rather than report a venue whose markets
            # have no books; the REST fallback below still covers watchlist
            # symbols.
            self._log.warning("aster_books_failed", error=str(exc)[:200])
            return {}

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Swept per symbol: this venue has no bulk open-interest source."""
        quotes = await self._fetch_bulk_bid_ask()
        # Mid per symbol with _price_for_oi's own fallback chain (bulk quotes,
        # then the cycle's books) - the sweep converts, this source still owns
        # where a price comes from.
        mids = {s: p for s in quotes if (p := self._price_for_oi(s)) > 0}
        try:
            return await self._oi.snapshot(sorted(quotes), mids=mids)
        except Exception as exc:
            self._log.warning("open_interest_sweep_failed", error=str(exc)[:200])
            return {}

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk records carry depth here, measured over sockets."""
        records = await super().fetch_liquidity(timestamp)
        books = await self._book_snapshot([r.symbol for r in records])
        return [
            replace(record, depth_usd=self._books.depth_usd(book, self.depth_range_pct), depth_basis="book")
            if (book := books.get(record.symbol))
            else record
            for record in records
        ]

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Served from the cycle's snapshot; REST only for what it missed."""
        book = self._books.cached().get(symbol)
        if book:
            bid, ask = self._books.bid_ask(book)
            if bid and ask:
                mid = (bid + ask) / 2
                return LiquidityRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange=self._name,
                    oi_usd=await self._fetch_single_oi(symbol),
                    bid_ask_pct=(ask - bid) / mid * 100,
                    depth_usd=self._books.depth_usd(book, depth_range_pct),
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book",
                )
        return await super().fetch_orderbook_depth(symbol, timestamp, depth_range_pct)

    def _price_for_oi(self, norm_symbol: str) -> float:
        """Mid from this cycle's data, for converting OI to USD."""
        quote = self._bulk_quotes.get(norm_symbol)
        if quote and quote[0] > 0 and quote[1] > 0:
            return (quote[0] + quote[1]) / 2
        book = self._books.cached().get(norm_symbol)
        if book:
            bid, ask = self._books.bid_ask(book)
            if bid and ask:
                return (bid + ask) / 2
        return 0.0

    async def _fetch_single_oi(self, norm_symbol: str) -> float:
        """Aster: per-symbol OI via raw HTTP (Binance-compatible endpoint)."""
        import aiohttp

        url = f"{_ASTER_API_BASE}/fapi/v1/openInterest"
        try:
            async with aiohttp.ClientSession() as session, session.get(url, params={"symbol": norm_symbol}) as resp:
                data = await resp.json()
                # Response: "openInterest": "123.45", "symbol": "ETHUSDT", "time": ...
                oi_qty = float(data.get("openInterest", 0) or 0)
                if oi_qty <= 0:
                    return 0.0
                price = self._price_for_oi(norm_symbol)
                if price > 0:
                    return oi_qty * price
                # Nothing in this cycle priced the symbol - only then is a
                # per-symbol ticker worth its weight.
                ccxt_sym = self._find_ccxt_symbol(norm_symbol)
                if ccxt_sym and self._exchange:
                    ticker = await self._exchange.fetch_ticker(ccxt_sym)
                    last = float(ticker.get("last", 0) or 0)
                    if last > 0:
                        return oi_qty * last
                return oi_qty  # base-token fallback
        except Exception as exc:
            self._log.debug("aster_oi_fetch_failed", symbol=norm_symbol, error=str(exc))
            return 0.0


class ParadexDexSource(CcxtDexSource):
    """Paradex: ``fetchFundingRates`` not supported; extract from tickers."""

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        tickers = await self._exchange.fetch_tickers()
        records: list[FundingRateRecord] = []
        for ccxt_symbol, ticker in tickers.items():
            coin = _parse_coin(ccxt_symbol)
            if coin is None:
                continue
            info = ticker.get("info", {})
            rate = float(info.get("funding_rate", 0) or info.get("fundingRate", 0) or 0)
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=f"{coin}USDT",
                    exchange=self._name,
                    rate=rate,
                    rate_8h=rate,
                    interval_hours=8,
                    predicted_rate=None,
                )
            )
        return records


class ApexDexSource(CcxtDexSource):
    """Apex Omni: ``fetch_funding_rates()`` is unsupported, so funding is derived from
    ``fetch_tickers()`` ``info.fundingRate`` (hourly rate -> rate_8h = rate x 8).
    """

    def __init__(self, name: str = "apex") -> None:
        super().__init__(name)
        self._bulk_oi_cache: dict[str, float] = {}
        self._books = ApexBookSweep()

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        tickers = await self._exchange.fetch_tickers()
        records: list[FundingRateRecord] = []
        for ccxt_symbol, ticker in tickers.items():
            coin = _parse_coin(ccxt_symbol)
            if coin is None:
                continue
            if is_prediction_market(coin):
                continue
            info = ticker.get("info", {})
            raw = info.get("fundingRate")
            if raw is None:
                continue
            try:
                rate = float(raw)
            except TypeError, ValueError:
                continue

            # predicted_rate stays None: the mark/index premium is not a funding
            # forecast (same reasoning as hyperliquid_source). We trade on the
            # CURRENT rate; apex's own `predictedFundingRate` mean-reverts to a
            # baseline the charged history disproves, so it's unreliable too.
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=f"{coin}USDT",
                    exchange=self._name,
                    rate=rate,
                    rate_8h=rate * 8,  # apex fundingRate is hourly
                    interval_hours=1,
                    predicted_rate=None,
                )
            )
        return records

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Apex: info.open_interest (base tokens) x last price."""
        result: dict[str, float] = {}
        try:
            tickers = await self._exchange.fetch_tickers()
            for ccxt_symbol, ticker in tickers.items():
                coin = _parse_coin(ccxt_symbol)
                if coin is None or is_prediction_market(coin):
                    continue
                info = ticker.get("info", {})
                oi_base = float(info.get("openInterest", 0) or 0)
                price = float(ticker.get("last", 0) or 0)
                if oi_base > 0 and price > 0:
                    result[f"{coin}USDT"] = oi_base * price
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        self._bulk_oi_cache = result
        return result

    async def _fetch_single_oi(self, norm_symbol: str) -> float:
        """Reuse bulk-OI from this tick. Returns 0 on cold start."""
        return self._bulk_oi_cache.get(norm_symbol, 0.0)

    async def _book_snapshot(self, symbols: list[str]) -> dict[str, tuple[list, list]]:
        try:
            return await self._books.snapshot(symbols)
        except Exception as exc:
            self._log.warning("apex_books_failed", error=str(exc)[:200])
            return {}

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Quotes and depth from the sweep, open interest from the ticker."""
        oi_map = await self._fetch_bulk_oi()
        books = await self._book_snapshot(sorted(oi_map))
        records: list[LiquidityRecord] = []
        for symbol, oi_usd in oi_map.items():
            book = books.get(symbol)
            bid, ask = ApexBookSweep.bid_ask(book) if book else (0.0, 0.0)
            mid = (bid + ask) / 2
            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange=self._name,
                    oi_usd=oi_usd,
                    bid_ask_pct=((ask - bid) / mid * 100) if mid > 0 else 0.0,
                    depth_usd=(ApexBookSweep.depth_usd(book, self.depth_range_pct) if book else 0.0),
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book" if book else "",
                )
            )
        return records

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Served from the cycle's sweep - enrichment costs nothing here."""
        book = self._books.cached().get(symbol)
        if book is None:
            return None
        bid, ask = ApexBookSweep.bid_ask(book)
        if not (bid and ask):
            return None
        mid = (bid + ask) / 2
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange=self._name,
            oi_usd=await self._fetch_single_oi(symbol),
            bid_ask_pct=(ask - bid) / mid * 100,
            depth_usd=ApexBookSweep.depth_usd(book, depth_range_pct),
            best_bid=bid,
            best_ask=ask,
            depth_basis="book",
        )


# Registry - maps exchange name to the correct subclass. New DEX = add one line
# here (or create a subclass in a new file).

DEX_SOURCE_REGISTRY: dict[str, type[CcxtDexSource]] = {
    "lighter": LighterDexSource,
    "aster": AsterDexSource,
    "paradex": ParadexDexSource,
    "pacifica": PacificaDexSource,
    "apex": ApexDexSource,
}

# Non-CCXT DEX sources (raw HTTP / native SDK). Routed before the CCXT registry in
# ``create_dex_source``.
NativeDexSource = HyperliquidSource | DydxSource | ExtendedSource | EdgexSource
NATIVE_DEX_REGISTRY: dict[str, type[NativeDexSource]] = {
    "hyperliquid": HyperliquidSource,
    "dydx": DydxSource,
    "extended": ExtendedSource,
    "edgex": EdgexSource,
}


def create_dex_source(name: str, *, depth_range_pct: float = 1.0) -> CcxtDexSource | NativeDexSource:
    """Factory: native source first (raw HTTP), else CCXT subclass."""
    source: CcxtDexSource | NativeDexSource
    if native_klass := NATIVE_DEX_REGISTRY.get(name):
        source = native_klass()
    else:
        source = DEX_SOURCE_REGISTRY.get(name, CcxtDexSource)(name)
    # Native sources measure bulk depth too (dydx), so the setting has to reach
    # both branches - it took the ccxt-only path when introduced.
    source.depth_range_pct = depth_range_pct
    return source
