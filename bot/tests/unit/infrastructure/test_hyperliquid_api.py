"""Tests for HyperliquidApi - typed wrappers + asset cache."""

from __future__ import annotations

from typing import Any

import pytest

from bot.infrastructure.exchanges.hyperliquid.api import (
    TIF_ALO,
    TIF_GTC,
    TIF_IOC,
    AssetIndexCache,
    AssetNotFoundError,
    HyperliquidApi,
)


_TEST_PK = "0x" + "ab" * 32  # pragma: allowlist secret
_TEST_MASTER = "0xe239cdc5fbe977a8a141B72194D3CF8c41bC5BC6"


# Asset index cache


def test_asset_cache_starts_unloaded() -> None:
    cache = AssetIndexCache()
    assert not cache.loaded()


def test_asset_cache_populates_by_name_with_index() -> None:
    """The order entries appear in HL's ``universe`` is the asset index - pinning catches accidental
    sort that would silently misroute every order.
    """
    cache = AssetIndexCache()
    cache.populate(
        [
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
            {"name": "ETH", "szDecimals": 4, "maxLeverage": 50},
            {"name": "SOL", "szDecimals": 2, "maxLeverage": 20},
        ]
    )
    assert cache.loaded()
    assert cache.index_for("BTC") == 0
    assert cache.index_for("ETH") == 1
    assert cache.index_for("SOL") == 2
    assert cache.info_for("ETH")["sz_decimals"] == 4


def test_asset_cache_raises_on_unknown_symbol() -> None:
    cache = AssetIndexCache()
    cache.populate([{"name": "BTC"}])
    with pytest.raises(AssetNotFoundError, match="ARB"):
        cache.index_for("ARB")


def test_asset_cache_skips_malformed_entries() -> None:
    """Defensive: HL adds new asset types occasionally; rows without a ``name`` field shouldn't crash
    the cache populate.
    """
    cache = AssetIndexCache()
    cache.populate([{"name": "BTC"}, "not-a-dict", {"missingName": True}, {"name": "ETH"}])
    # BTC at idx 0, ETH at idx 3 (skipped rows still consume positions)
    assert cache.index_for("BTC") == 0
    assert cache.index_for("ETH") == 3


def test_asset_cache_info_for_raises_on_unknown() -> None:
    """``info_for`` mirrors ``index_for`` error semantics - unknown symbol raises AssetNotFoundError,
    not a bare KeyError that callers might confuse with dict access.
    """
    cache = AssetIndexCache()
    cache.populate([{"name": "BTC"}])
    with pytest.raises(AssetNotFoundError, match="UNKNOWN"):
        cache.info_for("UNKNOWN")


# Fake client recording calls


class _FakeClient:
    """Minimal HyperliquidClient stub: records calls and returns canned responses keyed by query/action
    type.
    """

    def __init__(self, info_responses: dict[str, Any] | None = None, exchange_response: Any = None) -> None:
        self._info = info_responses or {}
        self._exchange = exchange_response if exchange_response is not None else {"status": "ok", "response": {}}
        self.info_calls: list[dict[str, Any]] = []
        self.exchange_calls: list[dict[str, Any]] = []

    async def info(self, body: dict[str, Any]) -> Any:
        self.info_calls.append(body)
        return self._info.get(body["type"], {})

    async def exchange(
        self,
        *,
        action: dict[str, Any],
        nonce: int,
        signature: dict[str, Any],
        vault_address: str | None = None,
        expires_after: int | None = None,
    ) -> Any:
        self.exchange_calls.append(
            {
                "action": action,
                "nonce": nonce,
                "signature": signature,
                "vault": vault_address,
                "expires": expires_after,
            }
        )
        return self._exchange


def _make_api(client: _FakeClient) -> HyperliquidApi:
    return HyperliquidApi(
        client=client,  # type: ignore[arg-type]
        master_address=_TEST_MASTER,
        agent_private_key=_TEST_PK,
    )


# load_meta + asset index


@pytest.mark.asyncio
async def test_load_meta_populates_cache() -> None:
    client = _FakeClient(
        info_responses={
            "meta": {
                "universe": [
                    {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
                    {"name": "ETH", "szDecimals": 4, "maxLeverage": 50},
                ]
            }
        }
    )
    api = _make_api(client)
    await api.load_meta()
    assert api.asset_index("BTC") == 0
    assert api.asset_index("ETH") == 1


@pytest.mark.asyncio
async def test_ensure_assets_loaded_idempotent() -> None:
    """Calling repeatedly only fetches once - first fetch populates, subsequent are no-ops."""
    client = _FakeClient(info_responses={"meta": {"universe": [{"name": "BTC"}]}})
    api = _make_api(client)
    await api.ensure_assets_loaded()
    await api.ensure_assets_loaded()
    await api.ensure_assets_loaded()
    # Only the first ensure call fetched meta.
    meta_calls = [c for c in client.info_calls if c.get("type") == "meta"]
    assert len(meta_calls) == 1


# /info queries - body shape


@pytest.mark.asyncio
async def test_clearinghouse_state_query_uses_master_user() -> None:
    """Per-user queries set ``user`` to the master address (where the funds live), not the agent
    address (which is just a signing key).
    """
    client = _FakeClient(info_responses={"clearinghouseState": {"marginSummary": {}}})
    api = _make_api(client)
    await api.clearinghouse_state()
    assert client.info_calls == [{"type": "clearinghouseState", "user": _TEST_MASTER}]


@pytest.mark.asyncio
async def test_user_fills_with_start_time() -> None:
    """``startTime`` field is opt-in - when set, narrows the window."""
    client = _FakeClient(info_responses={"userFills": [{"time": 1}, {"time": 2}]})
    api = _make_api(client)
    fills = await api.user_fills(start_time_ms=123456789)
    assert fills == [{"time": 1}, {"time": 2}]
    assert client.info_calls[0]["startTime"] == 123456789


@pytest.mark.asyncio
async def test_user_fills_without_start_time() -> None:
    """No ``startTime`` -> field omitted (HL returns recent fills only)."""
    client = _FakeClient(info_responses={"userFills": []})
    api = _make_api(client)
    await api.user_fills()
    assert "startTime" not in client.info_calls[0]


@pytest.mark.asyncio
async def test_open_orders_returns_list() -> None:
    """``openOrders`` returns a list; defensive shape for non-list responses (rare malformed payloads
    from HL during deploys).
    """
    client = _FakeClient(info_responses={"openOrders": [{"oid": 1}, {"oid": 2}]})
    api = _make_api(client)
    orders = await api.open_orders()
    assert orders == [{"oid": 1}, {"oid": 2}]


@pytest.mark.asyncio
async def test_user_funding_since_returns_list() -> None:
    client = _FakeClient(info_responses={"userFunding": [{"time": 1, "delta": {}}]})
    api = _make_api(client)
    funding = await api.user_funding_since(start_time_ms=100)
    assert len(funding) == 1
    assert client.info_calls[0]["startTime"] == 100


@pytest.mark.asyncio
async def test_spot_clearinghouse_state_returns_dict() -> None:
    """Spot balances are read for treasury bridge-USDC checks before HL withdraws; this is the only
    path that surfaces them.
    """
    client = _FakeClient(info_responses={"spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "5.0"}]}})
    api = _make_api(client)
    res = await api.spot_clearinghouse_state()
    assert res["balances"][0]["coin"] == "USDC"
    assert client.info_calls[0] == {"type": "spotClearinghouseState", "user": _TEST_MASTER}


@pytest.mark.asyncio
async def test_l2_book_query_uses_coin_name() -> None:
    """L2 book queries take HL coin name (e.g. ``BTC``), not asset index - the /info shape differs from
    /exchange across the API.
    """
    client = _FakeClient(info_responses={"l2Book": {"coin": "BTC", "levels": [[], []]}})
    api = _make_api(client)
    res = await api.l2_book("BTC")
    assert res["coin"] == "BTC"
    assert client.info_calls[0] == {"type": "l2Book", "coin": "BTC"}


def test_asset_info_facade_returns_full_entry() -> None:
    """``asset_info`` is the gateway's hook for size precision + max leverage - must surface the
    szDecimals/maxLeverage fields.
    """
    cache = AssetIndexCache()
    cache.populate([{"name": "BTC", "szDecimals": 5, "maxLeverage": 50}])
    api = HyperliquidApi(
        client=_FakeClient(),  # type: ignore[arg-type]
        master_address=_TEST_MASTER,
        agent_private_key=_TEST_PK,
        asset_cache=cache,
    )
    info = api.asset_info("BTC")
    assert info["sz_decimals"] == 5
    assert info["max_leverage"] == 50


# /exchange - order placement body


@pytest.mark.asyncio
async def test_place_order_assembles_single_order_batch() -> None:
    """HL is batched-by-default; our single-order wrapper produces a one-element ``orders`` array with
    ``grouping=na``.
    """
    client = _FakeClient(
        exchange_response={
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 12345}}]}},
        }
    )
    api = _make_api(client)

    await api.place_order(
        asset_index=0,
        is_buy=True,
        price="50000",
        size="0.001",
        time_in_force=TIF_GTC,
    )
    assert len(client.exchange_calls) == 1
    action = client.exchange_calls[0]["action"]
    assert action["type"] == "order"
    assert action["grouping"] == "na"
    assert len(action["orders"]) == 1
    order = action["orders"][0]
    assert order == {
        "a": 0,
        "b": True,
        "p": "50000",
        "s": "0.001",
        "r": False,
        "t": {"limit": {"tif": "Gtc"}},
    }


@pytest.mark.asyncio
async def test_place_order_with_client_order_id() -> None:
    client = _FakeClient()
    api = _make_api(client)
    await api.place_order(
        asset_index=0,
        is_buy=True,
        price="1",
        size="1",
        client_order_id="0x" + "ab" * 16,
    )
    order = client.exchange_calls[0]["action"]["orders"][0]
    assert order["c"] == "0x" + "ab" * 16


@pytest.mark.asyncio
async def test_place_order_reduce_only_flag() -> None:
    client = _FakeClient()
    api = _make_api(client)
    await api.place_order(
        asset_index=0,
        is_buy=False,
        price="1",
        size="1",
        reduce_only=True,
    )
    assert client.exchange_calls[0]["action"]["orders"][0]["r"] is True


@pytest.mark.parametrize("tif", [TIF_GTC, TIF_IOC, TIF_ALO])
@pytest.mark.asyncio
async def test_place_order_tif_passes_through(tif: str) -> None:
    """TIF literals are the wire string HL expects - no translation."""
    client = _FakeClient()
    api = _make_api(client)
    await api.place_order(asset_index=0, is_buy=True, price="1", size="1", time_in_force=tif)
    assert client.exchange_calls[0]["action"]["orders"][0]["t"]["limit"]["tif"] == tif


# /exchange - cancel


@pytest.mark.asyncio
async def test_cancel_order_by_oid() -> None:
    client = _FakeClient()
    api = _make_api(client)
    await api.cancel_order(asset_index=0, order_id=999)
    action = client.exchange_calls[0]["action"]
    assert action == {"type": "cancel", "cancels": [{"a": 0, "o": 999}]}


@pytest.mark.asyncio
async def test_cancel_by_cloid() -> None:
    client = _FakeClient()
    api = _make_api(client)
    await api.cancel_order_by_client_id(asset_index=0, client_order_id="0xff" * 16)
    action = client.exchange_calls[0]["action"]
    assert action["type"] == "cancelByCloid"
    assert action["cancels"][0]["cloid"] == "0xff" * 16


# /exchange - leverage


@pytest.mark.asyncio
async def test_update_leverage_default_cross() -> None:
    """Bot defaults to cross-margin (shared collateral across perp positions)."""
    client = _FakeClient()
    api = _make_api(client)
    await api.update_leverage(asset_index=0, leverage=5)
    action = client.exchange_calls[0]["action"]
    assert action == {
        "type": "updateLeverage",
        "asset": 0,
        "isCross": True,
        "leverage": 5,
    }


@pytest.mark.asyncio
async def test_update_leverage_isolated() -> None:
    client = _FakeClient()
    api = _make_api(client)
    await api.update_leverage(asset_index=0, leverage=10, is_cross=False)
    assert client.exchange_calls[0]["action"]["isCross"] is False


# Signing wiring (nonce + agent PK)


@pytest.mark.asyncio
async def test_signed_action_carries_nonce_and_sig_shape() -> None:
    """Every L1 submission attaches the action's nonce (ms timestamp) + a {r, s, v} sig."""
    import time as time_mod

    client = _FakeClient()
    api = _make_api(client)
    before = int(time_mod.time() * 1000)
    await api.place_order(asset_index=0, is_buy=True, price="1", size="1")
    after = int(time_mod.time() * 1000)

    call = client.exchange_calls[0]
    assert before <= call["nonce"] <= after
    sig = call["signature"]
    assert set(sig) == {"r", "s", "v"}
    assert sig["r"].startswith("0x")
