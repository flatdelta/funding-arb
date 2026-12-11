"""Hyperliquid's open-interest cap, as a tradability veto."""

from __future__ import annotations

import socket
import time
from typing import Any

import aiohttp
import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol


_log = structlog.get_logger()

_INFO_URL = "https://api.hyperliquid.xyz/info"

# One venue read per TTL. The set changes on the venue's own cadence (assets
# enter and leave caps over hours, not seconds); the scan ticks every 120-300s,
# so five minutes keeps the list one-tick fresh without adding a request per
# tick.
_TTL_SEC = 300.0

_TIMEOUT_SEC = 10.0


class HyperliquidOiCapGuard:
    """TradabilityChecker decorator: capped-on-HL means not-tradable-now."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self._capped: frozenset[str] = frozenset()
        # None = never fetched. not 0.0: time.monotonic()'s epoch is arbitrary
        # (uptime on Linux), so `monotonic() - 0.0 >= TTL` is FALSE for the
        # first TTL after boot - the guard silently skipped its first refresh
        # on any host up for less than five minutes.
        self._fetched_at: float | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        if exchange.name == "hyperliquid" and symbol.value in self._capped:
            return False
        result: bool = self._base.is_tradable(symbol, exchange)
        return result

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Pass through: a cap is not a delisting."""
        result: bool = self._base.is_listed(symbol, exchange)
        return result

    async def maybe_refresh(self) -> None:
        """Refresh the cap set on TTL, then let the base do its own."""
        now = time.monotonic()
        if self._fetched_at is None or now - self._fetched_at >= _TTL_SEC:
            await self._refresh_caps()
            self._fetched_at = now
        await self._base.maybe_refresh()

    async def _refresh_caps(self) -> None:
        try:
            connector = aiohttp.TCPConnector(family=socket.AF_INET)
            async with (
                aiohttp.ClientSession(connector=connector) as session,
                session.post(
                    _INFO_URL,
                    json={"type": "perpsAtOpenInterestCap"},
                    timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SEC),
                ) as resp,
            ):
                payload = await resp.json(content_type=None)
        except Exception as exc:
            # Keep the last known set: emptying it would un-block capped assets
            # on a transient venue error, resurrecting the doomed round trip
            # this guard exists to save.
            _log.warning("hl_oi_cap_fetch_failed", error=str(exc)[:200])
            return
        if not isinstance(payload, list):
            _log.warning("hl_oi_cap_unexpected_shape", got=type(payload).__name__)
            return
        # The venue answers in its own coin names ("CANTO"); the bot's
        # canonical symbol is {coin}USDT regardless of settle currency - the
        # same normalisation the data_daemon writes.
        capped = frozenset(f"{coin}USDT" for coin in payload if isinstance(coin, str) and coin)
        if capped != self._capped:
            _log.info(
                "hl_oi_cap_updated",
                capped=sorted(capped),
                added=sorted(capped - self._capped),
                removed=sorted(self._capped - capped),
            )
        self._capped = capped
