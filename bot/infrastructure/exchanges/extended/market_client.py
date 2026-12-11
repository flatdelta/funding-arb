"""``ExtendedPublicClient`` - a minimal ccxt-shaped client over Extended's public REST API
(``https://api.starknet.extended.exchange/api/v1``).
"""

from __future__ import annotations

from typing import Any

import aiohttp


_BASE_URL = "https://api.starknet.extended.exchange/api/v1"


def _to_float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:  # pragma: no cover - defensive; Extended sends numeric strings
        return None


def _ccxt_symbol_for(name: str) -> str | None:
    """Extended native name ``ENA-USD`` -> ccxt-style ``ENA/USDC:USDC``."""
    base = name.split("-")[0]
    if not base:  # pragma: no cover - guard for malformed market name
        return None
    return f"{base}/USDC:USDC"


def _native_symbol_for(ccxt_symbol: str) -> str:
    """ccxt-style ``ENA/USDC:USDC`` -> Extended native ``ENA-USD``."""
    base = ccxt_symbol.split("/")[0]
    return f"{base}-USD"


class ExtendedPublicClient:
    """Duck-typed stand-in for a ccxt async client (public reads only)."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        # `markets` mirrors ccxt's attribute: CcxtTradabilityChecker sets it to
        # None then reads it back after load_markets().
        self.markets: dict[str, Any] | None = None

    async def _get_json(self, path: str) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        async with self._session.get(f"{_BASE_URL}{path}") as resp:
            return await resp.json()

    async def load_markets(self) -> dict[str, Any]:
        """Return ``{ccxt_symbol: unified_market_dict}`` for every perp market."""
        payload = await self._get_json("/info/markets")
        rows = payload.get("data") if isinstance(payload, dict) else payload
        markets: dict[str, Any] = {}
        for row in rows or []:
            if not isinstance(row, dict):  # pragma: no cover - per-row shape guard
                continue
            name = row.get("name")
            if not name or "-" not in name:
                continue
            ccxt_symbol = _ccxt_symbol_for(name)
            if ccxt_symbol is None:  # pragma: no cover - guarded by `-` check above
                continue
            tc = row.get("tradingConfig") or {}
            markets[ccxt_symbol] = {
                "symbol": ccxt_symbol,
                "base": name.split("-")[0],
                "quote": "USDC",
                "settle": "USDC",
                "active": row.get("status") == "ACTIVE",
                "contract": True,
                "swap": True,
                "type": "swap",
                "contractSize": 1,
                "precision": {
                    "amount": _to_float_or_none(tc.get("minOrderSizeChange")),
                    "price": _to_float_or_none(tc.get("minPriceChange")),
                },
                "limits": {
                    "amount": {"min": _to_float_or_none(tc.get("minOrderSize")), "max": None},
                    "cost": {"min": None},
                },
                "info": row,
            }
        self.markets = markets
        return markets

    async def fetch_order_book(self, symbol: str, limit: int = 1) -> dict[str, Any]:
        """Top-of-book for one market. ``symbol`` is the ccxt-style form."""
        native = _native_symbol_for(symbol)
        payload = await self._get_json(f"/info/markets/{native}/orderbook")
        data = payload.get("data") if isinstance(payload, dict) else {}
        data = data or {}
        bids = [[float(lvl["price"]), float(lvl["qty"])] for lvl in (data.get("bid") or [])]
        asks = [[float(lvl["price"]), float(lvl["qty"])] for lvl in (data.get("ask") or [])]
        return {"symbol": symbol, "bids": bids, "asks": asks, "timestamp": None}

    async def fetch_trades(self, symbol: str, since: int | None = None, limit: int | None = None) -> list[Any]:
        # No public trade feed wired; the dry_run maker model treats an empty
        # list as "no recent trades" and falls back to taker fills.
        return []

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
