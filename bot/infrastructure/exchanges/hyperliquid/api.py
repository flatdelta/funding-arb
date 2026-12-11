"""Typed wrappers around Hyperliquid's ``/info`` and ``/exchange``."""

from __future__ import annotations

import time
from threading import Lock
from typing import Any, cast

from bot.infrastructure.exchanges.hyperliquid.client import HyperliquidClient
from bot.infrastructure.exchanges.hyperliquid.signer import sign_l1_action


# HL time-in-force literal values. ``Gtc`` = good-till-cancelled (resting
# limit), ``Ioc`` = immediate-or-cancel (fill what crosses, drop the rest),
# ``Alo`` = add-liquidity-only (post-only; reject if would cross).
TIF_GTC = "Gtc"
TIF_IOC = "Ioc"
TIF_ALO = "Alo"


class AssetNotFoundError(KeyError):
    """Raised when the bot asks for a symbol that isn't in HL's universe."""


class AssetIndexCache:
    """Lazy mapping symbol -> asset index, populated from ``/info type=meta``."""

    def __init__(self) -> None:
        self._by_name: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._lock = Lock()

    def loaded(self) -> bool:
        return self._loaded

    def populate(self, universe: list[dict[str, Any]]) -> None:
        """Fill the cache from a ``meta.universe`` list (one dict per asset)."""
        with self._lock:
            self._by_name = {
                entry["name"]: {
                    "index": idx,
                    "name": entry["name"],
                    "sz_decimals": entry.get("szDecimals", 0),
                    "max_leverage": entry.get("maxLeverage", 1),
                    "only_isolated": entry.get("onlyIsolated", False),
                }
                for idx, entry in enumerate(universe)
                if isinstance(entry, dict) and "name" in entry
            }
            self._loaded = True

    def index_for(self, name: str) -> int:
        try:
            return cast("int", self._by_name[name]["index"])
        except KeyError:
            raise AssetNotFoundError(f"unknown HL perp symbol {name!r}; cache loaded={self._loaded}") from None

    def info_for(self, name: str) -> dict[str, Any]:
        try:
            return self._by_name[name]
        except KeyError:
            raise AssetNotFoundError(f"unknown HL perp symbol {name!r}") from None


class HyperliquidApi:
    """High-level typed methods over the REST client."""

    def __init__(
        self,
        *,
        client: HyperliquidClient,
        master_address: str,
        agent_private_key: str,
        is_mainnet: bool = True,
        asset_cache: AssetIndexCache | None = None,
    ) -> None:
        self._c = client
        self._master = master_address
        self._agent_pk = agent_private_key
        self._is_mainnet = is_mainnet
        self._assets = asset_cache or AssetIndexCache()

    # Asset universe

    async def load_meta(self) -> None:
        """Populate the asset-index cache. Idempotent - re-call to refresh if HL adds new perps
        mid-session (rare, usually startup-only).
        """
        meta = await self._c.info({"type": "meta"})
        universe = meta.get("universe", []) if isinstance(meta, dict) else []
        self._assets.populate(universe)

    async def ensure_assets_loaded(self) -> None:
        if not self._assets.loaded():
            await self.load_meta()

    def asset_index(self, name: str) -> int:
        """Resolve symbol (e.g. ``"BTC"``) to HL's asset index. Caller must have called
        ``ensure_assets_loaded`` (or ``load_meta``) before - this is sync to keep the signing path
        latency-flat.
        """
        return self._assets.index_for(name)

    def asset_info(self, name: str) -> dict[str, Any]:
        return self._assets.info_for(name)

    # /info - read queries

    async def clearinghouse_state(self) -> dict[str, Any]:
        """Perp account state - marginSummary, assetPositions, withdrawable."""
        res = await self._c.info({"type": "clearinghouseState", "user": self._master})
        return cast("dict[str, Any]", res) if isinstance(res, dict) else {}

    async def spot_clearinghouse_state(self) -> dict[str, Any]:
        """Spot account balances - list under ``balances``."""
        res = await self._c.info({"type": "spotClearinghouseState", "user": self._master})
        return cast("dict[str, Any]", res) if isinstance(res, dict) else {}

    async def open_orders(self) -> list[dict[str, Any]]:
        """Currently resting orders for the master."""
        res = await self._c.info({"type": "openOrders", "user": self._master})
        return res if isinstance(res, list) else []

    async def user_fills(self, start_time_ms: int | None = None) -> list[dict[str, Any]]:
        """Fills history. ``start_time_ms`` narrows the window; without it HL returns the most recent
        fills only.
        """
        body: dict[str, Any] = {"type": "userFills", "user": self._master}
        if start_time_ms is not None:
            body["startTime"] = start_time_ms
        res = await self._c.info(body)
        return res if isinstance(res, list) else []

    async def user_funding_since(self, start_time_ms: int) -> list[dict[str, Any]]:
        """Funding payments after ``start_time_ms``. Used by the bot's ``get_funding_payment_since``
        gateway method to attribute realised funding to a closed position.
        """
        res = await self._c.info({"type": "userFunding", "user": self._master, "startTime": start_time_ms})
        return res if isinstance(res, list) else []

    async def l2_book(self, coin: str) -> dict[str, Any]:
        """Order book snapshot for a coin (``coin`` = HL name, e.g. ``"BTC"``). Returns ``{"levels":
        [bids, asks], ...}``.
        """
        res = await self._c.info({"type": "l2Book", "coin": coin})
        return cast("dict[str, Any]", res) if isinstance(res, dict) else {}

    # /exchange - signed write actions

    async def place_order(
        self,
        *,
        asset_index: int,
        is_buy: bool,
        price: str,
        size: str,
        time_in_force: str = TIF_GTC,
        reduce_only: bool = False,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Place a single limit order. Wraps HL's batch ``order`` action with one sub-order - the bot
        doesn't currently batch.
        """
        order: dict[str, Any] = {
            "a": asset_index,
            "b": is_buy,
            "p": price,
            "s": size,
            "r": reduce_only,
            "t": {"limit": {"tif": time_in_force}},
        }
        if client_order_id is not None:
            order["c"] = client_order_id
        action = {
            "type": "order",
            "orders": [order],
            "grouping": "na",
        }
        return await self._submit_l1(action)

    async def cancel_order(
        self,
        *,
        asset_index: int,
        order_id: int,
    ) -> dict[str, Any]:
        """Cancel a single resting order by HL order id (``oid``)."""
        action = {
            "type": "cancel",
            "cancels": [{"a": asset_index, "o": order_id}],
        }
        return await self._submit_l1(action)

    async def cancel_order_by_client_id(
        self,
        *,
        asset_index: int,
        client_order_id: str,
    ) -> dict[str, Any]:
        """Cancel by our client-side id (``cloid``) - useful when the HL order id wasn't captured (e.g.
        response lost).
        """
        action = {
            "type": "cancelByCloid",
            "cancels": [{"asset": asset_index, "cloid": client_order_id}],
        }
        return await self._submit_l1(action)

    async def update_leverage(
        self,
        *,
        asset_index: int,
        leverage: int,
        is_cross: bool = True,
    ) -> dict[str, Any]:
        """Change leverage on a perp asset. ``is_cross=True`` shares margin across positions; ``False``
        isolates per-asset.
        """
        action = {
            "type": "updateLeverage",
            "asset": asset_index,
            "isCross": is_cross,
            "leverage": leverage,
        }
        return await self._submit_l1(action)

    # Internal: assemble + sign + submit L1 action

    async def _submit_l1(self, action: dict[str, Any]) -> dict[str, Any]:
        """Sign via agent PK and POST to /exchange. ``nonce`` is the current ms timestamp - must be
        monotonic across a session, which the master/agent combination handles via HL's per-account
        nonce window (last 100 nonces deduped server-side).
        """
        nonce = int(time.time() * 1000)
        signature = sign_l1_action(
            agent_private_key=self._agent_pk,
            action=action,
            nonce=nonce,
            is_mainnet=self._is_mainnet,
        )
        result = await self._c.exchange(action=action, nonce=nonce, signature=signature)
        if not isinstance(result, dict):  # pragma: no cover - defensive
            raise RuntimeError(f"HL /exchange returned non-dict for {action.get('type')!r}: {result!r}")
        return result
