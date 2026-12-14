"""CCXT-based CEX adapters (Binance, OKX, etc.)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from typing import Any

import aiohttp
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
from data_daemon.infrastructure.exchanges.backpack_book_ticker import BackpackBookTicker
from data_daemon.infrastructure.exchanges.backpack_books import BackpackBookSweep
from data_daemon.infrastructure.exchanges.binance_style_books import BinanceStyleBookStream
from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.bybit_books import BybitBookStream
from data_daemon.infrastructure.exchanges.cex_book_streams import (
    BitgetBookStream,
    GateBookStream,
    MexcBookStream,
    OkxBookStream,
    PhemexBookStream,
)
from data_daemon.infrastructure.exchanges.cex_book_streams_gzip import (
    BingxBookStream,
    HtxBookStream,
    KucoinBookStream,
)
from data_daemon.infrastructure.exchanges.contract_units import contract_size as _contract_size
from data_daemon.infrastructure.exchanges.open_interest_sweep import OpenInterestSweep
from data_daemon.infrastructure.exchanges.socket_depth import SocketDepthMixin
from shared.ccxt_attribution import apply_attribution_switch
from shared.funding_cadence import current_interval


log = structlog.get_logger()

# Long enough for one collection cycle's consumers to share a read, short
# enough that the next cycle sees fresh numbers.
_TICKERS_TTL_SEC = 45.0

# phemex's bulk ticker: v3 carries bid/ask, v2 does not, and ccxt has no
# implicit method past v2.
_PHEMEX_V3_TICKER_URL = "https://api.phemex.com/md/v3/ticker/24hr/all"

_CANONICAL_INTERVALS = (1, 2, 4, 8, 12, 24)


# Base class


class CcxtCexSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    """Single-exchange CEX data source backed by CCXT."""

    # Subclass overrides
    ccxt_id: str = ""
    ccxt_options: dict[str, Any] = {"defaultType": "swap"}
    default_interval: int = 8
    # Window for depth measured during the BULK pass. Only sources that measure
    # it there use this; the enrichment pass gets it as an argument.
    depth_range_pct: float = 1.0
    # True when this venue's funding interval is carried inline in
    # ``fetch_funding_rates`` but ccxt derives that inline value from the cached
    # ``markets`` metadata (``info.fundingInterval``) rather than the live funding
    # response. Such a venue looks "self-fresh" but actually goes stale over the
    # daemon's multi-day uptime: when the exchange moves a coin to a shorter
    # cadence (bybit LAB 4h -> hourly in a high-funding regime), the connect-time
    # markets snapshot misses it and every row is stamped with the stale interval.
    interval_from_market_metadata: bool = False
    # Per-symbol order-book depth fetch limit. Most venues accept 50; KuCoin
    # only allows 20 or 100 and rejects anything else with a hard error.
    orderbook_depth_limit: int = 50
    # Minimum spacing (ms) between ccxt requests, enforced by ccxt's leaky-bucket
    # throttler when set. None = leave ccxt's per-exchange default.
    rate_limit_ms: int | None = None

    # Cadence-derived intervals (the 100%-guarantee forward fix)
    # Authoritative interval source: the spacing of REAL settled-funding events
    # (fetch_funding_rate_history), derived via shared.funding_cadence. This is
    # immune to stale/wrong markets metadata (bybit reported 4h for LAB and HOME
    # while they settle hourly), and is venue-agnostic so new exchanges get it for
    # free.
    cadence_derivation_enabled: bool = True
    cadence_slice: int = 40  # symbols re-derived per funding tick
    cadence_history_limit: int = 12  # recent settlements fetched per symbol
    cadence_fetch_concurrency: int = 8
    # A venue whose stated cadence the DERIVATION refutes this many times in a
    # row stops being believed for that symbol: settlement spacing is then the
    # only evidence left standing.
    venue_word_distrust_after: int = 2

    def __init__(self) -> None:
        self._exchange: Any = None
        self._prefetched_intervals: dict[str, int] = {}
        # norm_symbol -> interval_hours, derived from real settlement spacing.
        # _cadence_intervals = TRUSTED (corroborated twice, used by the writer);
        # _cadence_pending = derived once, awaiting a confirming re-derivation.
        self._cadence_intervals: dict[str, int] = {}
        self._cadence_pending: dict[str, int] = {}
        # Symbols whose cached cadence the venue has just contradicted:
        # re-derived first on the next tick, ahead of the round-robin.
        self._cadence_recheck: set[str] = set()
        # norm_symbol -> consecutive derivations that refuted the venue's word.
        self._venue_word_conflicts: dict[str, int] = {}
        self._cadence_cursor = 0
        self._log = log.bind(exchange=self.exchange_name)
        self._tickers_cache: dict | None = None
        self._tickers_at: float = 0.0

    @property
    def exchange_name(self) -> str:
        return self.ccxt_id

    async def _tickers(self) -> dict:
        """One bulk-ticker read per cycle, shared by every consumer."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._tickers_cache is not None and (now - self._tickers_at) < _TICKERS_TTL_SEC:
            return self._tickers_cache
        data: dict = await self._exchange.fetch_tickers()
        self._tickers_cache = data
        self._tickers_at = now
        return data

    # lifecycle

    def last_response_headers(self) -> dict | None:
        """The venue's most recent response headers, for the rate-budget board. ccxt keeps them on the
        client; venues with no ccxt client underneath return None and stay unmetered.
        """
        return getattr(self._exchange, "last_response_headers", None) or None

    async def connect(self) -> None:
        import ccxt.async_support as ccxt_async

        klass = getattr(ccxt_async, self.ccxt_id, None)
        if klass is None:
            raise ValueError(f"CCXT has no exchange '{self.ccxt_id}'")

        config: dict[str, Any] = {"options": dict(self.ccxt_options)}
        if self.rate_limit_ms is not None:
            # ccxt serialises concurrent requests through a leaky-bucket
            # throttler; a larger rateLimit spaces the per-symbol depth calls
            # further apart so the venue stops throttling us (mexc 510).
            config["enableRateLimit"] = True
            config["rateLimit"] = self.rate_limit_ms
        self._configure(config)

        self._exchange = klass(config)
        apply_attribution_switch(self._exchange)
        await self._exchange.load_markets()
        n = sum(1 for m in self._exchange.markets.values() if m.get("swap") and m.get("linear"))
        self._log.info("cex_connected", markets=n)

        await self._prefetch_intervals()

    async def close(self) -> None:
        if self._exchange:
            await self._exchange.close()
            self._log.info("cex_disconnected")

    async def _reload_markets(self) -> None:
        """Refresh the ccxt markets cache so mid-run listings become visible."""
        try:
            await self._exchange.load_markets(reload=True)
        except Exception as exc:
            self._log.warning("markets_reload_failed", error=str(exc))

    # hooks

    def _configure(self, config: dict[str, Any]) -> None:
        """Override to modify CCXT config before instantiation."""

    async def _prefetch_intervals(self) -> None:
        """Override to fetch per-symbol intervals at connect time."""

    async def _refresh_intervals(self) -> None:
        """Re-fetch per-symbol intervals on a live cadence (per funding tick)."""
        # A failed reload must not break the funding tick - but it must not be
        # silent either. This reload is the only thing keeping the venue's word
        # fresh for the metadata sources, and `_extract_interval` now lets that
        # word overrule a derivation built from real settlements.
        try:
            await self._exchange.load_markets(reload=True)
        except Exception as exc:
            self._log.warning(
                "interval_refresh_reload_failed",
                exchange=self.exchange_name,
                exc_type=type(exc).__name__,
                error=str(exc)[:200],
            )
        await self._prefetch_intervals()

    async def _maybe_refresh_intervals(self) -> None:
        """Refresh intervals per tick iff this source resolves them out-of-band."""
        needs_refresh = (
            type(self)._prefetch_intervals is not CcxtCexSource._prefetch_intervals
            or self.interval_from_market_metadata
        )
        if needs_refresh:
            await self._refresh_intervals()

    def _normalise_coin(self, coin: str) -> str | None:
        """Override for exchange-specific coin name mapping."""
        return coin

    def _to_exchange_coin(self, base: str) -> str:
        """Override for reverse mapping (normalised -> exchange coin)."""
        return base

    def _is_target_market(self, ccxt_symbol: str) -> bool:
        """True if this CCXT symbol is a USDT-settled linear perpetual."""
        markets = getattr(self._exchange, "markets", None) if self._exchange else None
        if isinstance(markets, dict):
            market = markets.get(ccxt_symbol)
            if isinstance(market, dict):
                return bool(market.get("linear") and market.get("settle") == "USDT" and not market.get("expiry"))
        # Fallback when markets metadata absent: rely on canonical CCXT format.
        # ``BASE/USDT:USDT`` is unique to the perpetual contract.
        return ccxt_symbol.endswith("/USDT:USDT")

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        await self._maybe_refresh_intervals()
        raw = await self._exchange.fetch_funding_rates()
        # Re-derive a slice of symbols' true cadence from settled-funding spacing
        # before building rows, so this tick already benefits for the slice.
        await self._refresh_cadence_slice(raw)
        records: list[FundingRateRecord] = []
        seen: set[str] = set()

        for ccxt_symbol, data in raw.items():
            if not self._is_target_market(ccxt_symbol):
                continue
            rate = data.get("fundingRate")
            if rate is None:
                continue
            norm = self._normalise_symbol(ccxt_symbol)
            if norm is None or norm in seen:
                continue
            seen.add(norm)

            interval = self._extract_interval(data, norm_symbol=norm)
            rate_8h = rate * (8 / interval) if interval > 0 else rate

            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self.exchange_name,
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        await self._reload_markets()
        return await self.fetch_latest_prices(timestamp)

    async def fetch_latest_prices(self, timestamp: datetime) -> list[PriceRecord]:
        """The hourly collection minus the markets reload."""
        tickers = await self._tickers()
        records: list[PriceRecord] = []
        seen: set[str] = set()
        for ccxt_symbol, ticker in tickers.items():
            if not self._is_target_market(ccxt_symbol):
                continue
            norm = self._normalise_symbol(ccxt_symbol)
            if norm is None or norm in seen:
                continue
            seen.add(norm)
            # Fall back to the bid/ask mid whenever `last` is missing or
            # non-positive. MEXC (and other thin/new perps) report ``last = 0``
            # - not None - for a contract with no recent trade, even while the
            # order book is live.
            price = ticker.get("last")
            if price is None or price <= 0:
                bid = ticker.get("bid", 0) or 0
                ask = ticker.get("ask", 0) or 0
                price = (bid + ask) / 2 if bid > 0 and ask > 0 else 0
            if price and price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=norm,
                        exchange=self.exchange_name,
                        price=price,
                        price_time=_ms_to_datetime(ticker.get("timestamp")),
                    )
                )
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk liquidity collection. Subclasses override for exchange-specific APIs."""
        bid_ask = await self._fetch_bulk_bid_ask()
        oi_map = await self._fetch_bulk_oi()

        records: list[LiquidityRecord] = []
        # Merge: all symbols from either source
        all_syms = set(bid_ask.keys()) | set(oi_map.keys())

        for norm in all_syms:
            ba = bid_ask.get(norm, (0.0, 0.0))
            bid, ask = ba
            mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
            bid_ask_pct = ((ask - bid) / mid * 100) if mid > 0 else 0.0
            oi_usd = oi_map.get(norm, 0.0)

            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self.exchange_name,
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

    async def _bulk_bid_ask_from_tickers(self) -> dict[str, tuple[float, float]]:
        """Shared bulk bid/ask via fetch_tickers(), for venues whose unified tickers carry best bid/ask
        (Gate, BingX, HTX). Filters to target perps, dedups on the normalised symbol, drops
        non-positive quotes.
        """
        result: dict[str, tuple[float, float]] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                bid = float(data.get("bid", 0) or 0)
                ask = float(data.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        ccxt_sym = self._listed_ccxt_symbol(symbol)
        if ccxt_sym is None:
            self._log.debug("orderbook_symbol_not_listed", symbol=symbol)
            return None
        try:
            ob = await self._exchange.fetch_order_book(ccxt_sym, limit=self.orderbook_depth_limit)
            m = measure_book(
                _parse_ob_levels(ob.get("bids", [])),
                _parse_ob_levels(ob.get("asks", [])),
                band_pct=depth_range_pct,
                contract_size=_contract_size(self._exchange, ccxt_sym),
            )

            # An empty or one-sided book is an ANSWER - depth 0, measured - not
            # a failed read.
            oi_usd = (
                await self._fetch_single_oi(ccxt_sym, mid_price=(m.best_bid + m.best_ask) / 2) if m.two_sided else 0.0
            )

            return LiquidityRecord(
                timestamp=timestamp,
                symbol=symbol,
                exchange=self.exchange_name,
                oi_usd=oi_usd,
                bid_ask_pct=m.bid_ask_pct,
                depth_usd=m.depth_usd,
                best_bid=m.best_bid,
                best_ask=m.best_ask,
                depth_basis="rest",
            )
        except Exception as exc:
            # Surface the failure so the collector's ErrorCounters (bumped in
            # collect_liquidity._enrich_watchlist on a raised result) can count
            # it - swallowing to None here made rate-limits invisible on the
            # /health/daemon dashboard. Legit "no data" cases above still
            # return None; only genuine errors raise.
            self._log.warning("orderbook_fetch_failed", symbol=symbol, error=str(exc))
            raise

    async def _fetch_single_oi(self, ccxt_sym: str, mid_price: float = 0.0) -> float:
        """Fetch OI for a single symbol. Override for exchange-specific logic."""
        try:
            oi = await self._exchange.fetch_open_interest(ccxt_sym)
            value = float(oi.get("openInterestValue", 0) or 0)
            if value > 0:
                return value
            amount = float(oi.get("openInterestAmount", 0) or 0)
            if amount > 0 and mid_price > 0:
                return amount * mid_price
            return 0.0
        except Exception:
            return 0.0

    # cadence

    async def _refresh_cadence_slice(self, raw: dict[str, Any]) -> None:
        """Re-derive the true funding interval for the next round-robin slice of symbols from their
        settled-funding spacing, and cache it.
        """
        if not self.cadence_derivation_enabled or self._exchange is None:
            return
        targets = sorted(
            {norm for cs in raw if self._is_target_market(cs) and (norm := self._normalise_symbol(cs)) is not None}
        )
        n = len(targets)
        if n == 0:
            return
        start = self._cadence_cursor % n
        # Contradicted symbols go first: they are the ones we KNOW carry a stale
        # derivation, and every tick they wait is priced on the wrong cadence.
        target_set = set(targets)
        jumpers = [s for s in sorted(self._cadence_recheck) if s in target_set][: self.cadence_slice]
        self._cadence_recheck.difference_update(jumpers)
        room = self.cadence_slice - len(jumpers)
        sl = jumpers + [s for s in targets[start : start + room] if s not in jumpers]
        self._cadence_cursor = (start + room) % n
        # map norm -> a ccxt symbol present in this response
        norm_to_ccxt = {self._normalise_symbol(cs): cs for cs in raw if self._is_target_market(cs)}
        sem = asyncio.Semaphore(self.cadence_fetch_concurrency)

        async def one(norm: str) -> None:
            ccxt_sym = norm_to_ccxt.get(norm)
            if ccxt_sym is None:
                return
            async with sem:
                iv = await self._derive_symbol_cadence(ccxt_sym)
            self._corroborate(norm, iv, stated=self._venue_statement(raw.get(ccxt_sym) or {}, norm))

        await asyncio.gather(*(one(s) for s in sl))

    def _corroborate(self, norm: str, iv: int | None, *, stated: int | None = None) -> None:
        """Promote a derived interval to the trusted cache only after it has been derived identically
        on two consecutive refreshes of this symbol.
        """
        if iv is None:
            return
        if stated is not None:
            # Tally: does settlement spacing keep contradicting what the venue
            # says about this symbol? Two in a row and we stop believing the
            # venue here (see venue_word_distrust_after).
            self._venue_word_conflicts[norm] = 0 if stated == iv else self._venue_word_conflicts.get(norm, 0) + 1
        if self._cadence_intervals.get(norm) == iv:
            self._cadence_pending.pop(norm, None)
            return
        if stated == iv:
            # Two INDEPENDENT sources - settlement spacing and the venue's own
            # statement - already say the same thing. Waiting for a second
            # derivation adds no evidence, only hours: bitget re-timed PROMUSDT
            # from 1h back to 4h and we priced the old cadence for 6.6 of them
            # , over-accruing 4.26 USDT of funding that never settled and
            # overstating the pair's APR fourfold while it was the scanner's
            # business to rank it.
            self._cadence_intervals[norm] = iv
            self._cadence_pending.pop(norm, None)
            return
        if self._cadence_pending.get(norm) == iv:
            self._cadence_intervals[norm] = iv
            self._cadence_pending.pop(norm, None)
        else:
            self._cadence_pending[norm] = iv

    async def _derive_symbol_cadence(self, ccxt_symbol: str) -> int | None:
        """True interval for one symbol from recent settled-funding timestamps, or None if
        unavailable/insufficient (caller keeps the existing value).
        """
        try:
            hist = await self._exchange.fetch_funding_rate_history(ccxt_symbol, limit=self.cadence_history_limit)
        except Exception:
            return None
        ts = [int(h["timestamp"]) for h in hist if isinstance(h, dict) and h.get("timestamp")]
        return current_interval(ts)

    # interval

    def _stated_interval(self, data: dict[str, Any]) -> int | None:
        """What the venue says its cadence is, right now, in this payload."""
        iv_raw = data.get("interval")
        if iv_raw is not None:
            iv = self._parse_interval(iv_raw)
            if iv is not None:
                return iv
        info = data.get("info", {})
        fih = info.get("fundingIntervalHours")
        if fih is not None:
            try:
                return int(fih)
            except ValueError, TypeError:
                return None
        return None

    def _stated_interval_sourced(self, data: dict[str, Any]) -> tuple[int | None, str]:
        """``_stated_interval`` plus WHICH field answered."""
        iv_raw = data.get("interval")
        if iv_raw is not None:
            iv = self._parse_interval(iv_raw)
            if iv is not None:
                return iv, "payload_interval"
        info = data.get("info", {})
        fih = info.get("fundingIntervalHours")
        if fih is not None:
            try:
                return int(fih), "payload_info"
            except ValueError, TypeError:
                return None, "payload_info_unparsable"
        return None, "silent"

    def _venue_statement_sourced(self, data: dict[str, Any], norm_symbol: str = "") -> tuple[int | None, str]:
        """``_venue_statement`` plus the provenance of the answer."""
        stated, source = self._stated_interval_sourced(data)
        if stated is not None:
            return stated, source
        if norm_symbol and norm_symbol in self._prefetched_intervals:
            return self._prefetched_intervals[norm_symbol], "prefetched"
        return None, source

    def _venue_statement(self, data: dict[str, Any], norm_symbol: str = "") -> int | None:
        """What the venue says its cadence is right now, from wherever it says it."""
        stated = self._stated_interval(data)
        if stated is not None:
            return stated
        return self._prefetched_intervals.get(norm_symbol) if norm_symbol else None

    def _extract_interval(self, data: dict[str, Any], norm_symbol: str = "") -> int:
        """Extract funding interval from CCXT response."""
        stated, stated_source = self._venue_statement_sourced(data, norm_symbol)

        # 0. Settlement-spacing ground truth (immune to stale/wrong markets meta)
        #
        # ...but it yields when the venue CONTRADICTS it.
        cached = (
            self._cadence_intervals.get(norm_symbol) if (self.cadence_derivation_enabled and norm_symbol) else None
        )
        if cached is not None:
            if stated is not None and stated != cached:
                distrusted = self._venue_word_conflicts.get(norm_symbol, 0) >= self.venue_word_distrust_after
                self._log.info(
                    "cadence_cache_contradicted",
                    symbol=norm_symbol,
                    cached_interval_h=cached,
                    venue_interval_h=stated,
                    venue_word_source=stated_source,
                    resolution="cache_kept_venue_distrusted" if distrusted else "venue_wins",
                )
                self._cadence_recheck.add(norm_symbol)
                if not distrusted:
                    self._cadence_intervals.pop(norm_symbol, None)
                    self._cadence_pending.pop(norm_symbol, None)
                    return stated
            return cached

        # 1-2. The venue's own statement: ccxt's normalised field, then the
        # venue's info-level one.
        if stated is not None:
            return stated

        # 3. Prefetched cache
        if norm_symbol and norm_symbol in self._prefetched_intervals:
            return self._prefetched_intervals[norm_symbol]

        # 4. Timestamp delta
        ft = data.get("fundingTimestamp")
        nft = data.get("nextFundingTimestamp")
        if ft and nft and nft > ft:
            delta_h = (nft - ft) / 3_600_000
            snapped = self._snap_to_canonical(delta_h)
            if snapped is not None:
                return snapped

        # 5. Subclass default
        return self.default_interval

    @staticmethod
    def _parse_interval(raw: Any) -> int | None:
        """Parse CCXT interval value: "8h", "4h", 28800 (seconds), etc."""
        if isinstance(raw, (int, float)):
            val = int(raw)
            if val > 24:
                val = val // 3600
            return val if val > 0 else None
        if isinstance(raw, str):
            s = raw.strip().lower()
            if s.endswith("h"):
                try:
                    return int(s[:-1])
                except ValueError:
                    return None
        return None

    @staticmethod
    def _snap_to_canonical(hours: float) -> int | None:
        """Snap a float interval to the nearest canonical value."""
        if hours <= 0:
            return None
        return min(_CANONICAL_INTERVALS, key=lambda c: abs(c - hours))

    # symbol mapping

    def _normalise_symbol(self, ccxt_symbol: str) -> str | None:
        """CCXT ``ETH/USDT:USDT`` -> ``ETHUSDT``."""
        coin = ccxt_symbol.split("/")[0] if "/" in ccxt_symbol else ccxt_symbol
        if coin.endswith("USD") and not coin.endswith("USDT"):
            return None

        normalized_coin = self._normalise_coin(coin)
        if normalized_coin is None:
            return None

        return f"{normalized_coin}USDT" if not normalized_coin.endswith("USDT") else normalized_coin

    def _to_ccxt_symbol(self, norm_symbol: str) -> str | None:
        """``ETHUSDT`` -> CCXT market symbol for this exchange."""
        raw_base = norm_symbol.replace("USDT", "")
        base = self._to_exchange_coin(raw_base)

        candidates = [
            f"{base}/USDT:USDT",
            f"{base}/USDC:USDC",
        ]
        if raw_base != base:
            # The venue-coin mapping is a heuristic (e.g. binance TURBO ->
            # 1000TURBO). When the mapped market doesn't exist, fall back to
            # the unmapped base before giving up - the venue may list the plain
            # contract (or have delisted the prefixed one).
            candidates.extend([f"{raw_base}/USDT:USDT", f"{raw_base}/USDC:USDC"])
        if self._exchange and self._exchange.markets:
            for c in candidates:
                if c in self._exchange.markets:
                    return c
        return candidates[0]

    def _listed_ccxt_symbol(self, norm_symbol: str) -> str | None:
        """Like ``_to_ccxt_symbol`` but returns None when the markets dict is loaded and the venue
        genuinely doesn't list the symbol.
        """
        ccxt_sym = self._to_ccxt_symbol(norm_symbol)
        if ccxt_sym is None:
            return None
        markets = getattr(self._exchange, "markets", None) if self._exchange else None
        if isinstance(markets, dict) and markets:
            market = markets.get(ccxt_sym)
            if market is None:
                return None
            if isinstance(market, dict) and market.get("active") is False:
                return None
        return ccxt_sym


def _parse_ob_levels(levels: list) -> list[tuple[float, float]]:
    """Parse orderbook levels - handles [price, qty] and [price, qty, count]."""
    return [(float(lv[0]), float(lv[1])) for lv in levels if len(lv) >= 2]


# Subclasses


_BINANCE_1000_TOKENS: frozenset[str] = frozenset(
    {
        "PEPE",
        "SHIB",
        "BONK",
        "FLOKI",
        "LUNC",
        "SATS",
        "RATS",
        "CAT",
        "CHEEMS",
        "MOGCOIN",
        "WHY",
        "X",
        "APU",
        "TOSHI",
        "STARL",
        "AIDOGE",
        "BABYDOGE",
        "LADYS",
        "TURBO",
    }
)


class BinanceCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``<symbol>@depth20@100ms`` sockets rather than REST, for the same reason it
    does on aster - which is a Binance fork and identical on the wire. This venue's REST weight is
    shared between market data and order placement, and depth was the largest thing the daemon spent
    it on.
    """

    ccxt_id = "binanceusdm"
    ccxt_options = {"defaultType": "future"}
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = BinanceStyleBookStream("binance", "wss://fstream.binance.com/stream?streams=")
        self._oi = OpenInterestSweep("binance", "https://fapi.binance.com/fapi/v1/openInterest", unit="base")

    @property
    def exchange_name(self) -> str:
        return "binance"

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Swept per symbol, because this venue publishes no bulk source."""
        quotes = await self._fetch_bulk_bid_ask()
        ids = self._market_ids()
        mids = {
            native: (quote[0] + quote[1]) / 2
            for native, norm in ids.items()
            if (quote := quotes.get(norm)) and quote[0] > 0 and quote[1] > 0
        }
        try:
            usd = await self._oi.snapshot(sorted(ids), mids=mids)
        except Exception as exc:
            self._log.warning("open_interest_sweep_failed", error=str(exc)[:200])
            return {}
        return {norm: usd[native] for native, norm in ids.items() if native in usd}

    async def _prefetch_intervals(self) -> None:
        try:
            response = await self._exchange.fapiPublicGetFundingInfo()
            for item in response:
                sym = item.get("symbol", "")
                iv = item.get("fundingIntervalHours")
                if sym.endswith("USDT") and iv is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        self._prefetched_intervals[sym] = int(iv)
            self._log.info(
                "intervals_prefetched",
                count=len(self._prefetched_intervals),
            )
        except Exception as exc:
            self._log.warning("intervals_prefetch_failed", error=str(exc))

    async def _refresh_intervals(self) -> None:
        # ``fapiPublicGetFundingInfo`` is a fresh bulk call each time, so the
        # per-tick refresh needs no markets reload (unlike the metadata-based
        # sources).
        await self._prefetch_intervals()

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Binance: fetch_bids_asks() - 609/610 coverage."""
        result: dict[str, tuple[float, float]] = {}
        try:
            ba = await self._exchange.fetch_bids_asks()
            for ccxt_sym, data in ba.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                bid = float(data.get("bid", 0) or 0)
                ask = float(data.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    def _normalise_coin(self, coin: str) -> str | None:
        if coin.startswith("1000"):
            raw = coin[4:]
            if raw in _BINANCE_1000_TOKENS:
                return raw
        return coin

    def _to_exchange_coin(self, base: str) -> str:
        if base in _BINANCE_1000_TOKENS:
            return f"1000{base}"
        return base


class OkxCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from the ``books`` channel - 400 levels, one connection - rather than per-symbol
    REST.
    """

    ccxt_id = "okx"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = OkxBookStream()

    @property
    def exchange_name(self) -> str:
        return "okx"

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """OKX: fetch_tickers() - all 311/311 have bid/ask."""
        result: dict[str, tuple[float, float]] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                bid = float(data.get("bid", 0) or 0)
                ask = float(data.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """OKX: publicGetPublicOpenInterest(instType=SWAP) - bulk with oiUsd."""
        result: dict[str, float] = {}
        try:
            resp = await self._exchange.publicGetPublicOpenInterest(
                {"instType": "SWAP"},
            )
            for item in resp.get("data", []):
                inst_id = item.get("instId", "")
                # OKX instId: "BTC-USDT-SWAP" -> "BTCUSDT"
                if "USDT" not in inst_id:
                    continue
                parts = inst_id.split("-")
                if len(parts) >= 2:
                    norm = f"{parts[0]}USDT"
                    oi_usd = float(item.get("oiUsd", 0) or 0)
                    if oi_usd > 0:
                        result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class MexcCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``sub.depth.full`` at 50 levels, this venue's ceiling for the channel."""

    ccxt_id = "mexc"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8
    # mexc's contract depth endpoint throttles far harder than ccxt's 50ms
    # default (20/s): hourly watchlist enrichment fired ~20/s and every call
    # came back code 510 "Requests are too frequent". Space calls to ~2.9/s;
    # the bulk funding/price/OI paths are single calls so this only paces the
    # per-symbol depth enrichment (which is what mexc is rejecting).
    rate_limit_ms = 350

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = MexcBookStream()

    @property
    def exchange_name(self) -> str:
        return "mexc"

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        """MEXC's bulk ``/api/v1/contract/funding_rate`` (symbol optional) returns ``fundingRate`` +
        ``collectCycle`` (interval hours) for every contract in one call - CCXT's
        ``fetch_funding_rates`` is NotSupported, and the interval varies per contract: 4h is
        actually the most common, not 8h (e.g. GUA=4h, BTC=8h). ``rate_8h = rate * 8 /
        collectCycle``; contracts with a missing/garbage cycle fall back to ``default_interval``.
        """
        records: list[FundingRateRecord] = []
        seen: set[str] = set()
        for row in await self._fetch_bulk_funding():
            native = row.get("symbol")
            raw = row.get("fundingRate")
            if not isinstance(native, str) or not native.endswith("_USDT") or raw is None:
                continue
            norm = native.replace("_", "")
            if norm in seen:
                continue
            try:
                rate = float(raw)
            except TypeError, ValueError:
                continue
            seen.add(norm)
            interval = self.default_interval
            with contextlib.suppress(TypeError, ValueError):
                cycle = int(row.get("collectCycle"))  # type: ignore[arg-type]
                if cycle > 0:
                    interval = cycle
            rate_8h = rate * (8 / interval) if interval > 0 else rate
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange="mexc",
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    async def _fetch_bulk_funding(self) -> list[dict]:
        """One MEXC contract-API call: fundingRate + collectCycle for every contract (``symbol`` param
        omitted = all). Native symbols (``BTC_USDT``).
        """
        url = "https://contract.mexc.com/api/v1/contract/funding_rate"
        async with aiohttp.ClientSession() as session, session.get(url) as resp:
            data = await resp.json()
        rows = data.get("data") if isinstance(data, dict) else None
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        # MEXC's unified fetch_tickers carries best bid/ask (bid1/ask1).
        return await self._bulk_bid_ask_from_tickers()

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """OI in USD = holdVol (contracts) x contractSize x last price, all from the bulk ticker +
        loaded markets. (MEXC OI can be inflated - that is the venue's reported figure, not a
        parsing error.)
        """
        result: dict[str, float] = {}
        try:
            tickers = await self._tickers()
        except Exception as exc:  # pragma: no cover - per-call transient guard
            self._log.warning("bulk_oi_failed", error=str(exc))
            return result
        markets = self._exchange.markets or {}
        for ccxt_sym, ticker in tickers.items():
            if not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            if norm is None or norm in result:
                continue
            info = ticker.get("info") or {}
            market = markets.get(ccxt_sym) or {}
            try:
                hold = float(info.get("holdVol") or 0)
                csize = float(market.get("contractSize") or 0)
                price = float(ticker.get("last") or 0)
            except TypeError, ValueError:  # pragma: no cover - defensive; MEXC sends numbers
                continue
            oi = hold * csize * price
            if oi > 0:
                result[norm] = oi
        return result


class BybitCexSource(SocketDepthMixin, CcxtCexSource):
    ccxt_id = "bybit"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8
    # ccxt fills the funding-rate ``interval`` from the cached markets metadata
    # (``info.fundingInterval``), so it goes stale over the daemon's uptime when
    # bybit switches a coin's cadence (LAB 4h -> hourly). Force the per-tick
    # markets reload so the inline interval stays fresh.
    interval_from_market_metadata = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = BybitBookStream()

    @property
    def exchange_name(self) -> str:
        return "bybit"

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Bybit: fetch_tickers() carries bid/ask for all linear perps."""
        result: dict[str, tuple[float, float]] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                bid = float(data.get("bid", 0) or 0)
                ask = float(data.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Bybit: fetch_tickers() info carries openInterestValue (USD) per perp."""
        result: dict[str, float] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                info = data.get("info") or {}
                oi_usd = float(info.get("openInterestValue", 0) or 0)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class BitgetCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from the ``books`` channel, 500 levels on one connection. Not ``books15``: fifteen
    levels do not reach the edge of a 1% band on a liquid market.
    """

    ccxt_id = "bitget"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = BitgetBookStream()

    @property
    def exchange_name(self) -> str:
        return "bitget"

    async def _prefetch_intervals(self) -> None:
        """Bitget exposes the funding interval in market metadata (`info.fundInterval`), not in the
        funding-rate response - CCXT leaves the unified `interval` field None. Cache it from the
        markets already loaded at connect time; no extra API call.
        """
        markets = getattr(self._exchange, "markets", None) or {}
        for ccxt_sym, market in markets.items():
            if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            if norm is None:
                continue
            raw = (market.get("info") or {}).get("fundInterval")
            if raw is None:
                continue
            try:
                iv = int(raw)
            except ValueError, TypeError:
                continue
            if iv > 0:
                self._prefetched_intervals[norm] = iv
        self._log.info("intervals_prefetched", count=len(self._prefetched_intervals))

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Bitget: fetch_tickers() carries bid/ask for all linear perps."""
        result: dict[str, tuple[float, float]] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                bid = float(data.get("bid", 0) or 0)
                ask = float(data.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Bitget: fetch_tickers() info carries holdingAmount (base-coin OI); multiply by mark price
        for USD notional.
        """
        result: dict[str, float] = {}
        try:
            tickers = await self._tickers()
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                info = data.get("info") or {}
                amount = float(info.get("holdingAmount", 0) or 0)
                mark = float(data.get("markPrice") or data.get("last") or 0)
                oi_usd = amount * mark
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class KucoinCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``/contractMarket/level2Depth50`` over a socket whose address has to be minted
    per read: the venue hands out an endpoint and a short-lived token from REST before it will
    accept a connection.
    """

    ccxt_id = "kucoinfutures"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8
    # KuCoin's fetch_order_book rejects limit=50 ("limit argument must be 20 or
    # 100"); use 100 for the per-symbol depth probe.
    orderbook_depth_limit = 100

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = KucoinBookStream()

    @property
    def exchange_name(self) -> str:
        return "kucoin"

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        """KuCoin Futures does not implement CCXT's bulk ``fetch_funding_rates``."""
        markets = await self._exchange.fetch_markets()
        records: list[FundingRateRecord] = []
        seen: set[str] = set()

        for market in markets:
            if not isinstance(market, dict):
                continue
            ccxt_symbol = market.get("symbol")
            if not ccxt_symbol or not self._is_target_market(ccxt_symbol):
                continue
            info = market.get("info") or {}
            fr = info.get("fundingFeeRate")
            if fr is None:
                continue
            norm = self._normalise_symbol(ccxt_symbol)
            if norm is None or norm in seen:
                continue
            try:
                rate = float(fr)
            except ValueError, TypeError:
                continue
            seen.add(norm)

            interval = self.default_interval
            gran = info.get("fundingRateGranularity")
            if gran is not None:
                with contextlib.suppress(ValueError, TypeError):
                    candidate = int(float(gran) / 3_600_000)
                    if candidate > 0:
                        interval = candidate
            rate_8h = rate * (8 / interval) if interval > 0 else rate

            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self.exchange_name,
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """KuCoin best bid/ask in bulk."""
        result: dict[str, tuple[float, float]] = {}
        try:
            id_to_norm: dict[str, str] = {}
            for ccxt_sym, market in (self._exchange.markets or {}).items():
                if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                native = market.get("id")
                if norm and native:
                    id_to_norm[native] = norm

            resp = await self._exchange.futuresPublicGetAllTickers()
            for entry in resp.get("data") or []:
                norm = id_to_norm.get(entry.get("symbol"))
                if norm is None or norm in result:
                    continue
                try:
                    bid = float(entry.get("bestBidPrice") or 0)
                    ask = float(entry.get("bestAskPrice") or 0)
                except TypeError, ValueError:
                    continue
                if bid > 0 and ask > 0:
                    result[norm] = (bid, ask)
        except Exception as exc:
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
        return result

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """KuCoin has no CCXT unified ``fetch_open_interest``; OI lives on the ``/contracts/active``
        payload (same call as funding). ``openInterest`` is denominated in LOTS (lotSize=1 on USDT
        perps -> 1 lot = 1 contract) and ``multiplier`` is base-coin per contract (the OKX
        ``contractSize`` analog, e.g. XBT 0.001), so OI_usd = openInterest * multiplier * markPrice.
        """
        result: dict[str, float] = {}
        try:
            markets = await self._exchange.fetch_markets()
            for market in markets:
                if not isinstance(market, dict):
                    continue
                ccxt_sym = market.get("symbol")
                if not ccxt_sym or not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                info = market.get("info") or {}
                oi_raw = info.get("openInterest")
                mult_raw = info.get("multiplier")
                mark_raw = info.get("markPrice")
                if oi_raw is None or mult_raw is None or mark_raw is None:
                    continue
                oi_usd = float(oi_raw) * float(mult_raw) * float(mark_raw)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class GateCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``futures.order_book`` at 50 levels, matching the REST limit it replaces."""

    ccxt_id = "gate"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8  # ccxt populates the funding `interval` field ("8h")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = GateBookStream()

    @property
    def exchange_name(self) -> str:
        return "gate"

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        return await self._bulk_bid_ask_from_tickers()

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Gate has no ccxt unified `fetch_open_interest`; the futures ticker carries OI as
        `info.total_size` (in contracts). USD = total_size * contractSize (== Gate
        `quanto_multiplier`) * last price.
        """
        result: dict[str, float] = {}
        try:
            tickers = await self._tickers()
            markets = self._exchange.markets or {}
            for ccxt_sym, data in tickers.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                total_size = (data.get("info") or {}).get("total_size")
                last = data.get("last")
                if total_size is None or last is None:
                    continue
                market = markets.get(ccxt_sym) or {}
                contract_size = market.get("contractSize") or 1
                oi_usd = float(total_size) * float(contract_size) * float(last)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class BingxCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``<code>@depth20`` over gzip. Its heartbeat is the bare string ``Ping``, not
    JSON.
    """

    ccxt_id = "bingx"
    ccxt_options = {"defaultType": "swap"}
    # BingX leaves ccxt's unified `interval` None, but the funding response
    # carries fundingTimestamp/nextFundingTimestamp, so _extract_interval step 4
    # derives the real per-symbol interval (observed mostly 4h, some 8h/1h).
    # default 8h is only a last-resort fallback. There is no bulk OI endpoint
    # and none in the ticker payload, so it is swept per symbol below.
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = BingxBookStream()
        self._oi = OpenInterestSweep(
            "bingx",
            "https://open-api.bingx.com/openApi/swap/v2/quote/openInterest",
            payload_path=("data", "openInterest"),
            # 573,405,664 for BTC - already dollars, where binance and aster
            # answer in coins.
            unit="usd",
        )

    @property
    def exchange_name(self) -> str:
        return "bingx"

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """Swept per symbol, and the number is already USD."""
        ids = self._market_ids()
        if not ids:
            return {}
        try:
            values = await self._oi.snapshot(sorted(ids))
        except Exception as exc:
            self._log.warning("open_interest_sweep_failed", error=str(exc)[:200])
            return {}
        return {norm: values[native] for native, norm in ids.items() if native in values}

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        return await self._bulk_bid_ask_from_tickers()


class HtxCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``market.<code>.depth.step0``, 150 levels, gzip. Its heartbeat must be answered
    or the venue closes the connection part-way through a read.
    """

    ccxt_id = "htx"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = HtxBookStream()

    @property
    def exchange_name(self) -> str:
        return "htx"

    async def _prefetch_intervals(self) -> None:
        """HTX leaves ccxt's funding `interval` None but reports the funding period (hours) as
        `info.settlement_period` in market metadata. Cache it from the markets loaded at connect -
        no extra API call (mirrors Bitget).
        """
        markets = getattr(self._exchange, "markets", None) or {}
        for ccxt_sym, market in markets.items():
            if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            if norm is None:
                continue
            raw = (market.get("info") or {}).get("settlement_period")
            if raw is None or not str(raw).strip().isdigit():
                continue
            iv = int(raw)
            if iv > 0:
                self._prefetched_intervals[norm] = iv
        self._log.info("intervals_prefetched", count=len(self._prefetched_intervals))

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        return await self._bulk_bid_ask_from_tickers()

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """HTX: ccxt `fetch_open_interests()` is bulk and returns `openInterestValue` in USD per
        contract.
        """
        result: dict[str, float] = {}
        try:
            ois = await self._exchange.fetch_open_interests()
            for ccxt_sym, data in ois.items():
                if not self._is_target_market(ccxt_sym):
                    continue
                norm = self._normalise_symbol(ccxt_sym)
                if norm is None or norm in result:
                    continue
                val = data.get("openInterestValue")
                if val is None:
                    continue
                oi_usd = float(val)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class PhemexCexSource(SocketDepthMixin, CcxtCexSource):
    """Depth comes from ``orderbook_p.subscribe``, which returns the entire book rather than a slice -
    thousands of levels per market, so the read is spread thinly across connections. The ``_p``
    matters: the older channel serves inverse contracts and quotes scaled integers.
    """

    """Phemex's CCXT unified layer is unreliable for bulk data: `fetch_tickers` returns a mis-scaled
    `last` (BTC~0.0123) and no bid/ask, and there is no bulk `fetch_funding_rates`. The v2
    bulk-ticker implicit method `v2GetMdV2Ticker24hrAll` (`/md/v2/ticker/24hr/all`) returns real
    decimals: `fundingRateRr`, `openInterestRv` (base coin), `markPriceRp`, `closeRp`.
    """

    ccxt_id = "phemex"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 8

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._books = PhemexBookStream()

    @property
    def exchange_name(self) -> str:
        return "phemex"

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Quotes from the same v3 row the rest of the venue already reads."""
        result: dict[str, tuple[float, float]] = {}
        try:
            rows = await self._v2_rows()
        except Exception as exc:  # pragma: no cover - per-call transient guard
            self._log.warning("bulk_bid_ask_failed", error=str(exc))
            return result
        for norm, row in rows.items():
            try:
                bid = float(row.get("bidRp") or 0)
                ask = float(row.get("askRp") or 0)
            except TypeError, ValueError:  # pragma: no cover - venue sends numbers
                continue
            # Two-sided only: a mark echoed into both sides reads as a flawless
            # spread, which is how the thinnest markets scored best on
            # extended.
            if ask > bid > 0:
                result[norm] = (bid, ask)
        return result

    async def _prefetch_intervals(self) -> None:
        """Phemex reports the funding period as `info.fundingInterval` in SECONDS (28800 = 8h) in
        market metadata. Cache hours per symbol.
        """
        markets = getattr(self._exchange, "markets", None) or {}
        for ccxt_sym, market in markets.items():
            if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            if norm is None:
                continue
            raw = (market.get("info") or {}).get("fundingInterval")
            if raw is None or not str(raw).strip().isdigit():
                continue
            iv = int(raw) // 3600
            if iv > 0:
                self._prefetched_intervals[norm] = iv
        self._log.info("intervals_prefetched", count=len(self._prefetched_intervals))

    async def _v2_rows(self) -> dict[str, dict[str, Any]]:
        """{norm_symbol: bulk-ticker-row} for USDT-M perps."""
        markets = self._exchange.markets or {}
        id_to_norm: dict[str, str] = {}
        for ccxt_sym, market in markets.items():
            if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            native = market.get("id")
            if norm and native:
                id_to_norm[native] = norm
        resp = await self._exchange.fetch(f"{_PHEMEX_V3_TICKER_URL}", "GET")
        out: dict[str, dict[str, Any]] = {}
        for row in resp.get("result") or []:
            norm = id_to_norm.get(row.get("symbol"))
            if norm and norm not in out:
                out[norm] = row
        return out

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        await self._maybe_refresh_intervals()
        records: list[FundingRateRecord] = []
        try:
            rows = await self._v2_rows()
        except Exception as exc:
            self._log.warning("funding_fetch_failed", error=str(exc))
            return records
        for norm, row in rows.items():
            fr = row.get("fundingRateRr")
            if fr is None:
                continue
            try:
                rate = float(fr)
            except TypeError, ValueError:
                continue
            interval = self._prefetched_intervals.get(norm, self.default_interval)
            rate_8h = rate * (8 / interval) if interval > 0 else rate
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self.exchange_name,
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        records: list[PriceRecord] = []
        try:
            rows = await self._v2_rows()
        except Exception as exc:
            self._log.warning("price_fetch_failed", error=str(exc))
            return records
        for norm, row in rows.items():
            # v3 renamed both of v2's price fields - closeRp -> lastRp and
            # markPriceRp -> markRp. Read either, because a missing name here
            # does not raise, it silently drops the symbol.
            raw = row.get("lastRp") or row.get("closeRp") or row.get("markRp") or row.get("markPriceRp")
            if raw is None:
                continue
            try:
                price = float(raw)
            except TypeError, ValueError:
                continue
            if price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=norm,
                        exchange=self.exchange_name,
                        price=price,
                    )
                )
        return records

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """OI = openInterestRv (base coin) * markPriceRp (USD)."""
        result: dict[str, float] = {}
        try:
            rows = await self._v2_rows()
            for norm, row in rows.items():
                oi = row.get("openInterestRv")
                mark = row.get("markRp") or row.get("markPriceRp")
                if oi is None or mark is None:
                    continue
                oi_usd = float(oi) * float(mark)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


class BackpackCexSource(SocketDepthMixin, CcxtCexSource):
    """Backpack is USDC-margined only (no USDT perps), e.g. ``SOL/USDC:USDC`` (native id
    ``SOL_USDC_PERP``). The base ``_normalise_symbol`` keys off the base coin (-> ``SOLUSDT``) and
    ``_to_ccxt_symbol`` already tries a USDC candidate, so no symbol-mapping override is needed - HL
    is the precedent for treating a USDC venue's funding as comparable cross-venue.
    """

    ccxt_id = "backpack"
    ccxt_options = {"defaultType": "swap"}
    default_interval = 1

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._book_ticker = BackpackBookTicker()
        self._books = BackpackBookSweep()

    @property
    def exchange_name(self) -> str:
        return "backpack"

    async def _fetch_bulk_bid_ask(self) -> dict[str, tuple[float, float]]:
        """Top of book for every perp, from one socket subscribe."""
        id_to_norm = self._id_to_norm()
        if not id_to_norm:
            return {}
        try:
            quotes = await self._book_ticker.snapshot(list(id_to_norm))
        except Exception as exc:
            # Degrade to an OI-only picture rather than report an empty venue -
            # the same choice lighter and pacifica make.
            self._log.warning("backpack_book_ticker_failed", error=str(exc)[:200])
            return {}
        return {norm: quote for native, quote in quotes.items() if (norm := id_to_norm.get(native)) is not None}

    async def _prefetch_intervals(self) -> None:
        """Backpack reports `info.fundingInterval` in MILLISECONDS (3,600,000 = 1h). Cache hours per
        symbol (uniform 1h today, but read per-symbol).
        """
        markets = getattr(self._exchange, "markets", None) or {}
        for ccxt_sym, market in markets.items():
            if not isinstance(market, dict) or not (market.get("swap") and market.get("linear")):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            if norm is None:
                continue
            raw = (market.get("info") or {}).get("fundingInterval")
            if raw is None or not str(raw).strip().isdigit():
                continue
            iv = int(raw) // 3_600_000
            if iv > 0:
                self._prefetched_intervals[norm] = iv
        self._log.info("intervals_prefetched", count=len(self._prefetched_intervals))

    def _market_ids(self) -> dict[str, str]:
        """SocketDepthMixin's map, from backpack's own USDC-aware one."""
        return self._id_to_norm()

    def _id_to_norm(self) -> dict[str, str]:
        """{native id (SOL_USDC_PERP): norm (SOLUSDT)} for linear perps."""
        out: dict[str, str] = {}
        for ccxt_sym, market in (self._exchange.markets or {}).items():
            if not isinstance(market, dict) or not (market.get("swap") and market.get("linear")):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            native = market.get("id")
            if norm and native:
                out[native] = norm
        return out

    @staticmethod
    def _rows(resp: Any) -> list[Any]:
        return resp if isinstance(resp, list) else (resp.get("result") or [])

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        await self._maybe_refresh_intervals()
        records: list[FundingRateRecord] = []
        try:
            id_to_norm = self._id_to_norm()
            rows = self._rows(await self._exchange.publicGetApiV1MarkPrices())
        except Exception as exc:
            self._log.warning("funding_fetch_failed", error=str(exc))
            return records
        seen: set[str] = set()
        for row in rows:
            norm = id_to_norm.get(row.get("symbol"))
            if norm is None or norm in seen:
                continue
            fr = row.get("fundingRate")
            if fr is None:
                continue
            try:
                rate = float(fr)
            except TypeError, ValueError:
                continue
            seen.add(norm)
            interval = self._prefetched_intervals.get(norm, self.default_interval)
            rate_8h = rate * (8 / interval) if interval > 0 else rate
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=norm,
                    exchange=self.exchange_name,
                    rate=rate,
                    rate_8h=rate_8h,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        records: list[PriceRecord] = []
        try:
            id_to_norm = self._id_to_norm()
            rows = self._rows(await self._exchange.publicGetApiV1MarkPrices())
        except Exception as exc:
            self._log.warning("price_fetch_failed", error=str(exc))
            return records
        seen: set[str] = set()
        for row in rows:
            norm = id_to_norm.get(row.get("symbol"))
            if norm is None or norm in seen:
                continue
            raw = row.get("markPrice")
            if raw is None:
                continue
            try:
                price = float(raw)
            except TypeError, ValueError:
                continue
            if price > 0:
                seen.add(norm)
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=norm,
                        exchange=self.exchange_name,
                        price=price,
                    )
                )
        return records

    async def _fetch_bulk_oi(self) -> dict[str, float]:
        """OI (base coin) from `/api/v1/openInterest`, * markPrice (from `/api/v1/markPrices`) for USD."""
        result: dict[str, float] = {}
        try:
            id_to_norm = self._id_to_norm()
            marks = {
                r.get("symbol"): r.get("markPrice")
                for r in self._rows(await self._exchange.publicGetApiV1MarkPrices())
            }
            for row in self._rows(await self._exchange.publicGetApiV1OpenInterest()):
                native = row.get("symbol")
                norm = id_to_norm.get(native)
                oi = row.get("openInterest")
                mark = marks.get(native)
                if norm is None or norm in result or oi is None or mark is None:
                    continue
                oi_usd = float(oi) * float(mark)
                if oi_usd > 0:
                    result[norm] = oi_usd
        except Exception as exc:
            self._log.warning("bulk_oi_failed", error=str(exc))
        return result


# Registry - new CEX = subclass + 1 line here

CEX_SOURCE_REGISTRY: dict[str, type[CcxtCexSource]] = {
    "binance": BinanceCexSource,
    "okx": OkxCexSource,
    "mexc": MexcCexSource,
    "bybit": BybitCexSource,
    "bitget": BitgetCexSource,
    "kucoin": KucoinCexSource,
    "gate": GateCexSource,
    "bingx": BingxCexSource,
    "htx": HtxCexSource,
    "phemex": PhemexCexSource,
    "backpack": BackpackCexSource,
}


# CEX venues with no ccxt class, served by a native shim. The DEX side has had
# this since hyperliquid; coinw is the first CEX to need it.
NATIVE_CEX_REGISTRY: dict[str, type] = {}


def _load_native_cex() -> None:
    """Imported lazily so the native shims stay optional at import time."""
    from data_daemon.infrastructure.exchanges.coinw_source import CoinwSource

    NATIVE_CEX_REGISTRY.setdefault("coinw", CoinwSource)


def create_cex_source(
    name: str,
    *,
    depth_range_pct: float = 1.0,
) -> Any:
    """Factory: create a CEX source by name, native shim first."""
    _load_native_cex()
    if native := NATIVE_CEX_REGISTRY.get(name):
        source = native()
    else:
        klass = CEX_SOURCE_REGISTRY.get(name)
        if klass is None:
            known = ", ".join(sorted({*CEX_SOURCE_REGISTRY, *NATIVE_CEX_REGISTRY}))
            raise ValueError(f"Unknown CEX '{name}'. Available: {known}")
        source = klass()
    source.depth_range_pct = depth_range_pct
    return source
