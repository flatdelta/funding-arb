"""CcxtTradabilityChecker - checks market.active from CCXT markets."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol


logger = structlog.get_logger()

_DEFAULT_REFRESH_INTERVAL = timedelta(hours=1)


def _to_ccxt_symbol(bot_symbol: str) -> list[str]:
    """Convert 'BTCUSDT' to possible CCXT market keys."""
    upper = bot_symbol.upper()
    candidates: list[str] = []
    if upper.endswith("USDT"):
        base = bot_symbol[:-4]
        candidates.append(f"{base}/USDT:USDT")
        candidates.append(f"{base}/USDT")
        candidates.append(f"{base}/USDC:USDC")
        candidates.append(f"{base}/USDC")
    elif upper.endswith("USDC"):
        base = bot_symbol[:-4]
        candidates.append(f"{base}/USDC:USDC")
        candidates.append(f"{base}/USDC")
        candidates.append(f"{base}/USDT:USDT")
        candidates.append(f"{base}/USDT")
    else:
        candidates.append(bot_symbol)
    return candidates


class CcxtTradabilityChecker:
    """TradabilityChecker backed by CCXT market.active field."""

    def __init__(
        self,
        refresh_interval: timedelta = _DEFAULT_REFRESH_INTERVAL,
    ) -> None:
        self._markets: dict[str, dict[str, Any]] = {}
        self._loaded_exchanges: set[str] = set()
        self._clients: dict[str, Any] = {}
        self._last_refresh: dict[str, datetime] = {}
        self._refresh_interval = refresh_interval
        self._reported_unloaded: set[str] = set()

    async def load(self, exchange: Exchange, ccxt_client: Any) -> None:
        """Load markets from a CCXT client. Call once per exchange at startup."""
        exch_name = str(exchange).lower()
        self._clients[exch_name] = ccxt_client
        await self._refresh_exchange(exch_name, ccxt_client)

    async def maybe_refresh(self) -> None:
        """Refresh stale exchanges. Call from tick loop - cheap no-op if fresh."""
        now = datetime.now(UTC)
        for exch_name, client in self._clients.items():
            last = self._last_refresh.get(exch_name)
            if last is not None and (now - last) < self._refresh_interval:
                continue
            await self._refresh_exchange(exch_name, client)

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Can this symbol be entered on this exchange right now?"""
        return self.is_listed(symbol, exchange)

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        """Does the venue still list this market?"""
        exch_name = str(exchange).lower()

        if exch_name not in self._loaded_exchanges:
            # Once per venue, not once per question: the scanner asks about
            # every pair on every tick, and one venue that failed to load
            # floods the log. Each failed load attempt is logged on its own as
            # tradability_load_markets_failed.
            if exch_name not in self._reported_unloaded:
                self._reported_unloaded.add(exch_name)
                logger.warning(
                    "tradability_exchange_not_loaded",
                    exchange=exch_name,
                    first_symbol=str(symbol),
                    reason="markets never loaded; every symbol on this venue is refused (fail-closed)",
                )
            return False

        candidates = _to_ccxt_symbol(str(symbol))

        for ccxt_sym in candidates:
            key = f"{exch_name}:{ccxt_sym}"
            market = self._markets.get(key)
            if market is not None:
                return bool(market.get("active", False))

        logger.debug(
            "tradability_symbol_not_found",
            symbol=str(symbol),
            exchange=exch_name,
        )
        return False

    def is_loaded(self, exchange: Exchange) -> bool:
        """Check if an exchange has been loaded."""
        return str(exchange).lower() in self._loaded_exchanges

    async def _refresh_exchange(self, exch_name: str, ccxt_client: Any) -> None:
        """Reload markets for one exchange."""
        try:
            ccxt_client.markets = None
            await ccxt_client.load_markets()
            if ccxt_client.markets is None:  # pragma: no cover - markets-load failure (returns empty)
                return
        except Exception as exc:  # pragma: no cover - markets-load network failure
            logger.warning(
                "tradability_load_markets_failed",
                exchange=exch_name,
                error=repr(exc),
            )
            return

        active_count = 0
        inactive_count = 0

        # Clear old entries for this exchange
        self._markets = {k: v for k, v in self._markets.items() if not k.startswith(f"{exch_name}:")}

        for sym, market in ccxt_client.markets.items():
            key = f"{exch_name}:{sym}"
            self._markets[key] = market
            if market.get("active"):
                active_count += 1
            else:
                inactive_count += 1

        self._loaded_exchanges.add(exch_name)
        self._last_refresh[exch_name] = datetime.now(UTC)

        logger.info(
            "tradability_loaded",
            exchange=exch_name,
            active=active_count,
            inactive=inactive_count,
        )

    async def close(self) -> None:
        """Close all cached CCXT clients."""
        for name, client in self._clients.items():
            with contextlib.suppress(Exception):
                await client.close()
                logger.debug("ccxt_client_closed", exchange=name)
        self._clients.clear()
        self._loaded_exchanges.clear()
