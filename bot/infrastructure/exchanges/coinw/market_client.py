"""CoinW public market reads, shaped like a ccxt client."""

from __future__ import annotations

from typing import Any

import aiohttp


_BASE_URL = "https://api.coinw.com"


def _to_float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _ccxt_symbol_for(name: str, quote: str = "usdt") -> str:
    tail = (quote or "usdt").upper()
    return f"{name.upper()}/{tail}:{tail}"


def _base_for(ccxt_symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``btc``, which is what the depth call wants."""
    return ccxt_symbol.split("/")[0].lower()


class CoinwPublicClient:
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
            return await resp.json(content_type=None)

    async def load_markets(self) -> dict[str, Any]:
        """``{ccxt_symbol: unified_market_dict}`` for every online contract."""
        payload = await self._get_json("/v1/perpum/instruments")
        rows = payload.get("data") if isinstance(payload, dict) else payload
        markets: dict[str, Any] = {}
        for row in rows or []:
            if not isinstance(row, dict):  # pragma: no cover - per-row shape guard
                continue
            name = row.get("name")
            if not name:
                continue
            quote = str(row.get("quote") or "usdt")
            ccxt_symbol = _ccxt_symbol_for(str(name), quote)
            markets[ccxt_symbol] = {
                "symbol": ccxt_symbol,
                "base": str(name).upper(),
                "quote": quote.upper(),
                "settle": quote.upper(),
                "active": row.get("status") == "online",
                "contract": True,
                "swap": True,
                "type": "swap",
                "contractSize": 1,
                "precision": {
                    "amount": _to_float_or_none(row.get("oneLotSize")),
                    "price": None,
                },
                "limits": {
                    "amount": {
                        "min": _to_float_or_none(row.get("minSize")),
                        "max": _to_float_or_none(row.get("oneMaxPosition")),
                    },
                    "cost": {"min": None},
                    "leverage": {
                        "min": _to_float_or_none(row.get("minLeverage")),
                        "max": _to_float_or_none(row.get("maxLeverage")),
                    },
                },
                "info": row,
            }
        self.markets = markets
        return markets

    async def fetch_order_book(self, symbol: str, limit: int = 1) -> dict[str, Any]:
        """Book for one market. ``symbol`` is the ccxt-style form."""
        payload = await self._get_json(f"/v1/perpumPublic/depth?base={_base_for(symbol)}")
        data = payload.get("data") if isinstance(payload, dict) else {}
        data = data or {}
        bids = [
            [float(lvl["p"]), float(lvl["m"])]
            for lvl in (data.get("bids") or [])
            if isinstance(lvl, dict) and lvl.get("p") is not None and lvl.get("m") is not None
        ]
        asks = [
            [float(lvl["p"]), float(lvl["m"])]
            for lvl in (data.get("asks") or [])
            if isinstance(lvl, dict) and lvl.get("p") is not None and lvl.get("m") is not None
        ]
        return {"symbol": symbol, "bids": bids, "asks": asks, "timestamp": data.get("t")}

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
