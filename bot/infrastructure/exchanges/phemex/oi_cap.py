"""Phemex's open-interest cap, as a tradability veto."""

from __future__ import annotations

import socket
import time
from typing import Any

import aiohttp
import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol


_log = structlog.get_logger()

_PRODUCTS_URL = "https://api.phemex.com/public/products"
_TICKERS_URL = "https://api.phemex.com/md/v3/ticker/24hr/all"

# Two venue reads per TTL for the whole book, not one per candidate. Open
# interest moves on the venue's cadence (hours), the scan ticks every 120-300s;
# five minutes keeps the set one-tick fresh.
_TTL_SEC = 300.0

_TIMEOUT_SEC = 10.0


class PhemexOiCapGuard:
    """TradabilityChecker decorator: reduce-only on phemex means not-tradable-now."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self._capped: frozenset[str] = frozenset()
        # None = never fetched - see the hyperliquid twin for why 0.0 is wrong
        # (monotonic epoch = uptime; first refresh silently skipped on hosts up
        # for less than the TTL).
        self._fetched_at: float | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        if exchange.name == "phemex" and symbol.value in self._capped:
            return False
        result: bool = self._base.is_tradable(symbol, exchange)
        return result

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Pass through: a cap is not a delisting."""
        result: bool = self._base.is_listed(symbol, exchange)
        return result

    async def maybe_refresh(self) -> None:
        """Refresh the capped set on TTL, then let the base do its own."""
        now = time.monotonic()
        if self._fetched_at is None or now - self._fetched_at >= _TTL_SEC:
            await self._refresh_caps()
            self._fetched_at = now
        await self._base.maybe_refresh()

    async def _refresh_caps(self) -> None:
        try:
            connector = aiohttp.TCPConnector(family=socket.AF_INET)
            timeout = aiohttp.ClientTimeout(total=_TIMEOUT_SEC)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                async with session.get(_PRODUCTS_URL) as resp:
                    products = await resp.json(content_type=None)
                async with session.get(_TICKERS_URL) as resp:
                    tickers = await resp.json(content_type=None)
        except Exception as exc:
            # Keep the last known set - see the module docstring on why
            # emptying it is the more expensive mistake.
            _log.warning("phemex_oi_cap_fetch_failed", error=str(exc)[:200])
            return

        caps = _usd_caps(products)
        if not caps:
            _log.warning("phemex_oi_cap_no_products")
            return
        capped = _capped_symbols(caps, tickers)
        if capped is None:
            return
        if capped != self._capped:
            _log.info(
                "phemex_oi_cap_updated",
                count=len(capped),
                added=sorted(capped - self._capped)[:20],
                removed=sorted(self._capped - capped)[:20],
            )
        self._capped = capped


def _usd_caps(products: Any) -> dict[str, float]:
    """symbol -> USD open-interest ceiling, skipping the uncapped ones."""
    if not isinstance(products, dict):
        _log.warning("phemex_oi_cap_unexpected_products", got=type(products).__name__)
        return {}
    rows = (products.get("data") or {}).get("perpProductsV2")
    if not isinstance(rows, list):
        _log.warning("phemex_oi_cap_unexpected_products", got=type(rows).__name__)
        return {}
    caps: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        cap = _as_float(row.get("maxOI"))
        # -1 (and 0/absent) mean the venue set no ceiling here.
        if isinstance(symbol, str) and symbol and cap > 0:
            caps[symbol] = cap
    return caps


def _capped_symbols(caps: dict[str, float], tickers: Any) -> frozenset[str] | None:
    """Symbols whose live notional OI has reached their USD ceiling."""
    rows = tickers.get("result") if isinstance(tickers, dict) else None
    if not isinstance(rows, list):
        _log.warning("phemex_oi_cap_unexpected_tickers", got=type(rows).__name__)
        return None
    capped: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        cap = caps.get(symbol) if isinstance(symbol, str) else None
        if cap is None:
            continue
        # openInterestRv is in TOKENS, the ceiling is in USD - the whole point
        # of the mark-price multiplication.
        notional = _as_float(row.get("openInterestRv")) * _as_float(row.get("markRp"))
        if notional > 0 and notional >= cap:
            capped.add(str(symbol))
    return frozenset(capped)


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except TypeError, ValueError:
        return 0.0
