"""Fetches top-of-book quotes via CCXT public API (no keys required). Used as the QuoteSource backing
DryRunExchangeGateway.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.public_trade import PublicTrade
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.profiles import try_profile_for as _try_profile
from shared.ccxt_attribution import apply_attribution_switch


logger = structlog.get_logger()

# A BadSymbol can also mean "delisted", so reloading is rate-limited rather
# than tied to every miss.
_MARKETS_RELOAD_TTL_SEC = 600.0

# Guard: ccxt may not be installed in dev/test sandbox.
try:
    import ccxt.async_support as ccxt_async
except ImportError:
    ccxt_async = None


# Per-exchange transport facts come from the profile registry. Venues not yet
# registered fall through to a 1:1 ccxt id mapping with a depth=1 / has-BBO
# default - historical callers (e.g. bybit) keep working without a profile.
def _ccxt_id_for(exchange_name: str) -> str:
    profile = _try_profile(Exchange(exchange_name))
    if profile is not None and profile.ccxt_class_id is not None:
        return profile.ccxt_class_id
    return exchange_name


def _min_orderbook_depth_for(exchange_name: str) -> int:
    profile = _try_profile(Exchange(exchange_name))
    return profile.min_orderbook_depth if profile is not None else 1


def _ticker_has_bbo(exchange_name: str) -> bool:
    profile = _try_profile(Exchange(exchange_name))
    return profile.ticker_has_bbo if profile is not None else True


class CcxtPublicQuoteSource:
    """Implements the QuoteSource protocol for DryRunExchangeGateway."""

    def __init__(self, exchange_name: str) -> None:
        self._name = exchange_name
        self._client: Any = None
        # -inf so the first BadSymbol always earns a reload.
        self._markets_loaded_at = float("-inf")

    async def _ensure_client(self) -> None:
        if self._client is not None:
            return
        # Venues with no ccxt class (e.g. Extended) supply a native ccxt-shaped
        # client via the profile's make_metadata_client. The orderbook quote
        # path below only needs `fetch_order_book` / `fetch_trades`, which the
        # adapter implements.
        profile = _try_profile(Exchange(self._name))
        if profile is not None and profile.ccxt_class_id is None:
            client = profile.make_metadata_client()
            if client is None:  # pragma: no cover - defensive; non-ccxt profiles override make_metadata_client
                raise RuntimeError(f"no metadata client for non-ccxt venue '{self._name}'")
            self._client = client
            return
        if ccxt_async is None:
            raise RuntimeError("ccxt not installed")
        ccxt_id = _ccxt_id_for(self._name)
        cls = getattr(ccxt_async, ccxt_id, None)
        if cls is None:
            raise RuntimeError(f"CCXT has no exchange '{ccxt_id}'")
        self._client = cls({"enableRateLimit": True})
        apply_attribution_switch(self._client)

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        await self._ensure_client()
        ccxt_symbol = _to_ccxt_symbol(symbol.value, self._name)

        try:
            return await self._quote(symbol, ccxt_symbol)
        except Exception as exc:
            # "No such symbol" from a client whose market list was loaded once,
            # at boot, and never again.
            if type(exc).__name__ != "BadSymbol" or not await self._reload_markets():
                raise
            return await self._quote(symbol, ccxt_symbol)

    async def _quote(self, symbol: Symbol, ccxt_symbol: str) -> MarketQuote:
        if not _ticker_has_bbo(self._name):
            return await self._quote_from_orderbook(symbol, ccxt_symbol)

        return await self._quote_from_ticker(symbol, ccxt_symbol)

    async def _reload_markets(self) -> bool:
        """Re-read the venue's market list, at most once per TTL."""
        loader = getattr(self._client, "load_markets", None)
        if loader is None:
            return False
        now = time.monotonic()
        if now - self._markets_loaded_at < _MARKETS_RELOAD_TTL_SEC:
            return False
        self._markets_loaded_at = now
        try:
            await loader(True)
        except Exception as exc:
            logger.warning(
                "quote_source_markets_reload_failed",
                exchange=self._name,
                error=f"{type(exc).__name__}: {exc}"[:200],
            )
            return False
        logger.info("quote_source_markets_reloaded", exchange=self._name)
        return True

    async def _quote_from_ticker(self, symbol: Symbol, ccxt_symbol: str) -> MarketQuote:
        ticker = await self._client.fetch_ticker(ccxt_symbol)

        bid = _to_decimal(ticker.get("bid"))
        ask = _to_decimal(ticker.get("ask"))

        # Fallback: use last/close when bid or ask missing
        if bid <= 0 or ask <= 0:
            last = _to_decimal(ticker.get("last")) or _to_decimal(ticker.get("close"))
            if last > 0:
                logger.debug(
                    "quote_ticker_bbo_missing_using_last",
                    symbol=symbol.value,
                    exchange=self._name,
                    last=str(last),
                )
                bid = last if bid <= 0 else bid
                ask = last if ask <= 0 else ask
            else:
                return await self._quote_from_orderbook(symbol, ccxt_symbol)

        bid_vol = _to_decimal(ticker.get("bidVolume"))
        ask_vol = _to_decimal(ticker.get("askVolume"))

        return MarketQuote(
            symbol=symbol,
            exchange=Exchange(self._name),
            bid=Price(bid),
            ask=Price(ask),
            bid_quantity=Quantity(bid_vol),
            ask_quantity=Quantity(ask_vol),
            timestamp=datetime.now(tz=UTC),
        )

    async def _quote_from_orderbook(self, symbol: Symbol, ccxt_symbol: str) -> MarketQuote:
        depth = _min_orderbook_depth_for(self._name)
        ob = await self._client.fetch_order_book(ccxt_symbol, limit=depth)

        bids = ob.get("bids") or []
        asks = ob.get("asks") or []

        if not bids or not asks:
            raise ValueError(f"No orderbook for {symbol.value} on {self._name}: bids={len(bids)}, asks={len(asks)}")

        bid_price = Decimal(str(bids[0][0]))
        bid_qty = Decimal(str(bids[0][1]))
        ask_price = Decimal(str(asks[0][0]))
        ask_qty = Decimal(str(asks[0][1]))

        return MarketQuote(
            symbol=symbol,
            exchange=Exchange(self._name),
            bid=Price(bid_price),
            ask=Price(ask_price),
            bid_quantity=Quantity(bid_qty),
            ask_quantity=Quantity(ask_qty),
            timestamp=datetime.now(tz=UTC),
        )

    async def get_recent_trades(
        self,
        symbol: Symbol,
        *,
        since: datetime,
        limit: int = 50,
    ) -> list[PublicTrade]:
        """Fetch public trades since `since` for the trade-flow maker-fill model."""
        await self._ensure_client()
        ccxt_symbol = _to_ccxt_symbol(symbol.value, self._name)
        since_ms = int(since.timestamp() * 1000)
        try:
            raw = await self._client.fetch_trades(ccxt_symbol, since=since_ms, limit=limit)
        except Exception as exc:  # pragma: no cover - per-call transient guard
            logger.debug(
                "fetch_trades_failed",
                symbol=symbol.value,
                exchange=self._name,
                error=repr(exc),
            )
            return []

        out: list[PublicTrade] = []
        for t in raw:
            price = _to_decimal(t.get("price"))
            ts_ms = t.get("timestamp")
            if price <= 0 or ts_ms is None:  # pragma: no cover - malformed-trade guard
                continue
            ts = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
            if ts < since:  # CCXT `since` is approximate; double-filter here for correctness.
                continue
            out.append(
                PublicTrade(
                    symbol=symbol,
                    exchange=Exchange(self._name),
                    price=price,
                    timestamp=ts,
                )
            )
        out.sort(key=lambda x: x.timestamp)
        return out

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None


def _to_decimal(value: object) -> Decimal:
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


def _to_ccxt_symbol(bot_symbol: str, exchange: str) -> str:
    """Convert 'BTCUSDT' -> CCXT perp symbol via the venue profile."""
    profile = _try_profile(Exchange(exchange))
    if profile is not None:
        return profile.to_ccxt_symbol(bot_symbol)
    if bot_symbol.endswith("USDT"):  # pragma: no cover - unprofiled-venue fallback
        return f"{bot_symbol[:-4]}/USDT:USDT"
    return bot_symbol  # pragma: no cover - unprofiled-venue passthrough
