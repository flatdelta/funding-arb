"""``EdgexPublicClient`` - a minimal ccxt-shaped client over edgeX's public REST
(``https://pro.edgex.exchange/api/v1/public``).
"""

from __future__ import annotations

from typing import Any

import aiohttp


_BASE_URL = "https://pro.edgex.exchange/api/v1/public"


def _to_float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:  # pragma: no cover - defensive; edgeX sends numeric strings
        return None


def _ccxt_symbol_for(contract_name: str) -> str:
    """edgeX ``BTCUSD`` -> ccxt-style ``BTC/USDC:USDC``."""
    base = contract_name[:-3] if contract_name.endswith("USD") else contract_name
    return f"{base}/USDC:USDC"


class EdgexPublicClient:
    """Duck-typed stand-in for a ccxt async client (public reads only)."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self.markets: dict[str, Any] | None = None
        # ccxt_symbol -> contractId, populated by load_markets.
        self._contract_id: dict[str, str] = {}

    async def _get_json(self, path: str) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        async with self._session.get(f"{_BASE_URL}{path}") as resp:
            return await resp.json()

    async def load_markets(self) -> dict[str, Any]:
        payload = await self._get_json("/meta/getMetaData")
        data = payload.get("data") if isinstance(payload, dict) else None
        contracts = (data or {}).get("contractList") if isinstance(data, dict) else None
        markets: dict[str, Any] = {}
        contract_id: dict[str, str] = {}
        for c in contracts or []:
            name = c.get("contractName")
            cid = c.get("contractId")
            if not name or not cid or not c.get("enableTrade") or c.get("isStock"):
                continue
            if not name.endswith("USD"):
                continue
            ccxt_symbol = _ccxt_symbol_for(name)
            contract_id[ccxt_symbol] = cid
            markets[ccxt_symbol] = {
                "symbol": ccxt_symbol,
                "base": name[:-3],
                "quote": "USDC",
                "settle": "USDC",
                "active": True,
                "contract": True,
                "swap": True,
                "type": "swap",
                "contractSize": 1,
                "precision": {
                    "amount": _to_float_or_none(c.get("stepSize")),
                    "price": _to_float_or_none(c.get("tickSize")),
                },
                "limits": {
                    "amount": {"min": _to_float_or_none(c.get("minOrderSize")), "max": None},
                    "cost": {"min": None},
                },
                "info": c,
            }
        self.markets = markets
        self._contract_id = contract_id
        return markets

    async def fetch_order_book(self, symbol: str, limit: int = 1) -> dict[str, Any]:
        if not self._contract_id:
            await self.load_markets()
        cid = self._contract_id.get(symbol)
        if cid is None:
            return {"symbol": symbol, "bids": [], "asks": [], "timestamp": None}
        payload = await self._get_json(f"/quote/getDepth?contractId={cid}&level={max(limit, 15)}")
        data = payload.get("data") if isinstance(payload, dict) else None
        book = data[0] if isinstance(data, list) and data else {}
        bids = [[float(lvl["price"]), float(lvl["size"])] for lvl in (book.get("bids") or [])]
        asks = [[float(lvl["price"]), float(lvl["size"])] for lvl in (book.get("asks") or [])]
        return {"symbol": symbol, "bids": bids, "asks": asks, "timestamp": None}

    async def fetch_trades(self, symbol: str, since: int | None = None, limit: int | None = None) -> list[Any]:
        return []

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
