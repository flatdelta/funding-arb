"""Tests for HyperliquidGateway - composition of HL api + translation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderStatus,
    OrderTimeInForce,
    OrderType,
)
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.hyperliquid.client import HyperliquidAPIError
from bot.infrastructure.exchanges.hyperliquid.gateway import HyperliquidGateway
from bot.infrastructure.exchanges.hyperliquid.translation import (
    HYPERLIQUID_EXCHANGE,
    bot_client_order_id_to_hl_cloid,
)


# Fixtures


def _make_gateway(*, unified_margin: bool = False) -> tuple[HyperliquidGateway, MagicMock]:
    """Gateway with mocked HyperliquidApi. asset_index / asset_info are sync; api coroutines are
    AsyncMock so awaitable.
    """
    api = MagicMock()
    api.ensure_assets_loaded = AsyncMock()
    api.asset_index = MagicMock(return_value=0)
    api.asset_info = MagicMock(
        return_value={"index": 0, "name": "BTC", "sz_decimals": 5, "max_leverage": 40, "only_isolated": False}
    )
    api.l2_book = AsyncMock()
    api.place_order = AsyncMock()
    api.cancel_order = AsyncMock()
    api.cancel_order_by_client_id = AsyncMock()
    api.open_orders = AsyncMock(return_value=[])
    api.user_fills = AsyncMock(return_value=[])
    api.user_funding_since = AsyncMock(return_value=[])
    api.clearinghouse_state = AsyncMock(return_value={})
    api.spot_clearinghouse_state = AsyncMock(return_value={"balances": []})
    api.update_leverage = AsyncMock()
    api._c = MagicMock()
    api._c.close = AsyncMock()
    return HyperliquidGateway(api, unified_margin=unified_margin), api


def _btc_limit_buy(client_id: str | None = "bot-1", post_only: bool = False) -> OrderRequest:
    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000")),
        client_order_id=client_id,
        post_only=post_only,
    )


def _filled_response(oid: int = 12345, qty: str = "0.001", px: str = "50000") -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"filled": {"totalSz": qty, "avgPx": px, "oid": oid}}]},
        },
    }


def _resting_response(oid: int = 12345) -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"resting": {"oid": oid}}]},
        },
    }


def _error_response(msg: str = "Insufficient margin") -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"error": msg}]},
        },
    }


def _cancel_success() -> dict[str, Any]:
    return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}


# exchange property + lifecycle


def test_exchange_property() -> None:
    gw, _ = _make_gateway()
    assert gw.exchange == HYPERLIQUID_EXCHANGE


@pytest.mark.asyncio
async def test_preload_markets_warms_cache() -> None:
    gw, api = _make_gateway()
    await gw.preload_markets()
    api.ensure_assets_loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_releases_session() -> None:
    gw, api = _make_gateway()
    await gw.close()
    api._c.close.assert_awaited_once()


# get_quote


@pytest.mark.asyncio
async def test_get_quote_translates_l2_book() -> None:
    """Verifies coin (not symbol) is passed to api.l2_book and the response is translated to
    MarketQuote.
    """
    gw, api = _make_gateway()
    api.l2_book.return_value = {
        "coin": "BTC",
        "time": 1_776_944_455_000,
        "levels": [[{"px": "50000", "sz": "0.5"}], [{"px": "50001", "sz": "0.3"}]],
    }
    quote = await gw.get_quote(Symbol("BTCUSDT"))
    api.l2_book.assert_awaited_once_with("BTC")
    assert quote.bid.value == Decimal("50000")
    assert quote.ask.value == Decimal("50001")


# place_order - happy paths


@pytest.mark.asyncio
async def test_place_order_filled_response() -> None:
    """``filled`` response -> OrderResult.FILLED with qty/price/oid."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.FILLED
    assert result.filled_quantity.value == Decimal("0.001")
    assert result.fill_price is not None and result.fill_price.value == Decimal("50000")
    assert result.exchange_order_id == "12345"


@pytest.mark.asyncio
async def test_place_order_resting_response_is_open() -> None:
    """``resting`` response -> OrderResult.OPEN, no fill yet."""
    gw, api = _make_gateway()
    api.place_order.return_value = _resting_response(oid=99)
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.OPEN
    assert result.exchange_order_id == "99"
    assert result.filled_quantity.value == 0


@pytest.mark.asyncio
async def test_place_order_error_in_statuses() -> None:
    """Per-status error inside statuses -> REJECTED."""
    gw, api = _make_gateway()
    api.place_order.return_value = _error_response("Order would not satisfy maker fee")
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.REJECTED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quantity", "wire_size"),
    [
        ("1940.80", "1940.8"),  # step 0.10 rounding always leaves a trailing zero
        ("160.0", "160"),  # step 1.0 - integer sizes must not carry ".0"
        ("0.001", "0.001"),  # already canonical - unchanged
    ],
)
async def test_place_order_size_wire_format_is_canonical(quantity: str, wire_size: str) -> None:
    """HL recovers the action hash from the wire strings; the server re-serialises them normalised."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    request = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal(quantity)),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000")),
        client_order_id="bot-1",
    )
    await gw.place_order(request)
    assert api.place_order.await_args.kwargs["size"] == wire_size


@pytest.mark.asyncio
async def test_place_order_rejection_carries_venue_detail() -> None:
    """The venue's own error text must reach OrderResult.reject_detail - orders.error_message is the
    only record that outlives log rotation.
    """
    gw, api = _make_gateway()
    api.place_order.side_effect = HyperliquidAPIError("User or API Wallet 0xdead does not exist.", action_type="order")
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.REJECTED
    assert result.reject_detail is not None
    assert "does not exist" in result.reject_detail


@pytest.mark.asyncio
async def test_place_order_top_level_api_error_rejected() -> None:
    """HyperliquidAPIError raised mid-call (auth failure, bad nonce) -> REJECTED, not a re-raise."""
    gw, api = _make_gateway()
    api.place_order.side_effect = HyperliquidAPIError("Invalid signature", action_type="order")
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.REJECTED


@pytest.mark.asyncio
async def test_place_order_post_only_cross_classified() -> None:
    """post_only + 'would immediately match' error -> WOULD_CROSS reason."""
    gw, api = _make_gateway()
    api.place_order.side_effect = HyperliquidAPIError("Post only order would immediately match", action_type="order")
    result = await gw.place_order(_btc_limit_buy(post_only=True))
    assert result.status is OrderStatus.REJECTED
    assert result.reject_reason is not None
    assert result.reject_reason.value == "would_cross"


# place_order - translation correctness


@pytest.mark.asyncio
async def test_place_order_passes_asset_index_and_buy_flag() -> None:
    gw, api = _make_gateway()
    api.asset_index.return_value = 7
    api.place_order.return_value = _filled_response()
    await gw.place_order(_btc_limit_buy())
    call = api.place_order.call_args
    assert call.kwargs["asset_index"] == 7
    assert call.kwargs["is_buy"] is True


@pytest.mark.asyncio
async def test_place_order_short_is_sell() -> None:
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    sell_request = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.SHORT,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000")),
    )
    await gw.place_order(sell_request)
    assert api.place_order.call_args.kwargs["is_buy"] is False


@pytest.mark.asyncio
async def test_place_order_post_only_uses_alo_tif() -> None:
    """post_only=True -> HL TIF=Alo (Add-Liquidity-Only)."""
    gw, api = _make_gateway()
    api.place_order.return_value = _resting_response()
    await gw.place_order(_btc_limit_buy(post_only=True))
    assert api.place_order.call_args.kwargs["time_in_force"] == "Alo"


@pytest.mark.asyncio
async def test_place_order_ioc_tif() -> None:
    """OrderTimeInForce.IOC -> HL ``Ioc``."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000")),
        time_in_force=OrderTimeInForce.IOC,
    )
    await gw.place_order(req)
    assert api.place_order.call_args.kwargs["time_in_force"] == "Ioc"


@pytest.mark.asyncio
async def test_place_order_fok_maps_to_ioc() -> None:
    """HL doesn't have FOK natively; we approximate with IOC."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000")),
        time_in_force=OrderTimeInForce.FOK,
    )
    await gw.place_order(req)
    assert api.place_order.call_args.kwargs["time_in_force"] == "Ioc"


@pytest.mark.asyncio
async def test_place_order_market_becomes_ioc_with_caller_price() -> None:
    """OrderType.MARKET -> IOC at caller-supplied limit_price (HL has no native market type)."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.MARKET,
        limit_price=Price(Decimal("60000")),  # aggressive cross price
    )
    await gw.place_order(req)
    call = api.place_order.call_args
    assert call.kwargs["time_in_force"] == "Ioc"
    assert call.kwargs["price"] == "60000"


def _book(api, *, bid: str = "59900", ask: str = "60100") -> None:
    api.l2_book.return_value = {"levels": [[{"px": bid, "sz": "10", "n": 1}], [{"px": ask, "sz": "10", "n": 1}]]}


@pytest.mark.asyncio
async def test_market_without_price_is_priced_from_the_book() -> None:
    """HL has no MARKET type and the caller never supplies a price: every MARKET request in the open
    and close paths passes limit_price=None.
    """
    gw, api = _make_gateway()
    _book(api)
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.MARKET,
        limit_price=None,
    )

    await gw.place_order(req)

    # The order REACHED the venue - which for a week it never did.
    api.place_order.assert_awaited()
    # ask 60100 crossed by the 5% bound, then HL price rounding
    assert Decimal(api.place_order.call_args.kwargs["price"]) > Decimal("60100")


@pytest.mark.asyncio
async def test_a_sell_crosses_the_bid() -> None:
    gw, api = _make_gateway()
    _book(api)
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.SHORT,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.MARKET,
        limit_price=None,
    )

    await gw.place_order(req)

    assert Decimal(api.place_order.call_args.kwargs["price"]) < Decimal("59900")


@pytest.mark.asyncio
async def test_an_unquotable_venue_is_still_rejected() -> None:
    """Pricing off nothing is how a fill lands anywhere; refuse instead."""
    gw, api = _make_gateway()
    api.l2_book.side_effect = RuntimeError("venue down")
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.MARKET,
        limit_price=None,
    )

    result = await gw.place_order(req)

    assert result.status is OrderStatus.REJECTED
    api.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_caller_supplied_price_still_wins() -> None:
    """The old contract keeps working - nothing forces a book read."""
    gw, api = _make_gateway()
    api.l2_book.side_effect = AssertionError("must not read the book when given a price")
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.MARKET,
        limit_price=Price(Decimal("60000")),
    )

    await gw.place_order(req)

    assert api.place_order.call_args.kwargs["price"] == "60000"


@pytest.mark.asyncio
async def test_place_order_unknown_symbol_rejected() -> None:
    """AssetNotFoundError -> REJECTED (no api call attempted)."""
    from bot.infrastructure.exchanges.hyperliquid.api import AssetNotFoundError

    gw, api = _make_gateway()
    api.asset_index.side_effect = AssetNotFoundError("unknown symbol 'FAKE'")
    req = OrderRequest(
        symbol=Symbol("FAKEUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("1")),
    )
    result = await gw.place_order(req)
    assert result.status is OrderStatus.REJECTED
    api.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_place_order_client_id_hashed_to_cloid() -> None:
    """``client_order_id`` is hashed to HL cloid format (0x + 32 hex)."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    await gw.place_order(_btc_limit_buy(client_id="bot-abc"))
    cloid = api.place_order.call_args.kwargs["client_order_id"]
    assert cloid == bot_client_order_id_to_hl_cloid("bot-abc")


@pytest.mark.asyncio
async def test_place_order_no_client_id_omits_cloid() -> None:
    """When the bot doesn't supply a client_order_id, ``c`` is None (HL doesn't auto-generate)."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    await gw.place_order(_btc_limit_buy(client_id=None))
    assert api.place_order.call_args.kwargs["client_order_id"] is None


@pytest.mark.asyncio
async def test_place_order_size_as_string() -> None:
    """HL signs the action via msgpack - float-vs-string serialisation must match."""
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    await gw.place_order(_btc_limit_buy())
    assert isinstance(api.place_order.call_args.kwargs["size"], str)
    assert isinstance(api.place_order.call_args.kwargs["price"], str)


@pytest.mark.asyncio
async def test_place_order_rounds_btc_price_to_integer() -> None:
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.0001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("75443.34")),
    )
    await gw.place_order(req)
    assert api.place_order.call_args.kwargs["price"] == "75443"


@pytest.mark.asyncio
async def test_place_order_rounds_eth_price_to_one_dp() -> None:
    gw, api = _make_gateway()
    api.asset_info.return_value = {
        "index": 1,
        "name": "ETH",
        "sz_decimals": 4,
        "max_leverage": 50,
        "only_isolated": False,
    }
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("ETHUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.01")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("3500.123456")),
    )
    await gw.place_order(req)
    assert api.place_order.call_args.kwargs["price"] == "3500.1"


@pytest.mark.asyncio
async def test_place_order_price_normalises_trailing_zeros() -> None:
    """Decimal('50000.00') -> wire string '50000' (msgpack-pack canonicalises identically so
    signer/verifier agree).
    """
    gw, api = _make_gateway()
    api.place_order.return_value = _filled_response()
    req = OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal("50000.00")),
    )
    await gw.place_order(req)
    assert api.place_order.call_args.kwargs["price"] == "50000"


# cancel_order


@pytest.mark.asyncio
async def test_cancel_requires_at_least_one_id() -> None:
    gw, _ = _make_gateway()
    with pytest.raises(ValueError, match="requires either"):
        await gw.cancel_order(symbol=Symbol("BTCUSDT"))


@pytest.mark.asyncio
async def test_cancel_by_exchange_order_id() -> None:
    """Numeric oid path - uses api.cancel_order."""
    gw, api = _make_gateway()
    api.cancel_order.return_value = _cancel_success()
    snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    api.cancel_order.assert_awaited_once_with(asset_index=0, order_id=12345)
    assert snap.status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_by_client_id_hashes_to_cloid() -> None:
    gw, api = _make_gateway()
    api.cancel_order_by_client_id.return_value = _cancel_success()
    snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="bot-abc")
    expected_cloid = bot_client_order_id_to_hl_cloid("bot-abc")
    api.cancel_order_by_client_id.assert_awaited_once_with(asset_index=0, client_order_id=expected_cloid)
    assert snap.status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_unknown_order_returns_not_found() -> None:
    """HL surfaces 'never placed' / 'unknown oid' for orders it doesn't recognise - our gateway maps
    these to NOT_FOUND (not a raise).
    """
    gw, api = _make_gateway()
    api.cancel_order.side_effect = HyperliquidAPIError("Order was never placed")
    snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="99999")
    assert snap.status is OrderStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_cancel_other_error_reraises() -> None:
    """Non-not-found errors (auth, transport) propagate so retry layer engages."""
    gw, api = _make_gateway()
    api.cancel_order.side_effect = HyperliquidAPIError("Invalid signature")
    with pytest.raises(HyperliquidAPIError):
        await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="99999")


@pytest.mark.asyncio
async def test_cancel_nonsuccess_status_returns_not_found() -> None:
    """If HL returns ``{"status": "ok"}`` but with no 'success' in statuses, the order is treated as
    already gone (already filled or cancelled - both NOT_FOUND from our view).
    """
    gw, api = _make_gateway()
    api.cancel_order.return_value = {
        "status": "ok",
        "response": {"type": "cancel", "data": {"statuses": [{"error": "Order already filled"}]}},
    }
    snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.NOT_FOUND


# fetch_order


@pytest.mark.asyncio
async def test_fetch_order_requires_at_least_one_id() -> None:
    gw, _ = _make_gateway()
    with pytest.raises(ValueError, match="requires either"):
        await gw.fetch_order(symbol=Symbol("BTCUSDT"))


@pytest.mark.asyncio
async def test_fetch_order_resting_by_oid() -> None:
    """Order on the open-orders list -> translated to OPEN snapshot."""
    gw, api = _make_gateway()
    api.open_orders.return_value = [{"coin": "BTC", "oid": 12345, "origSz": "0.001", "sz": "0.001", "cloid": "0xabc"}]
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.OPEN
    assert snap.exchange_order_id == "12345"


@pytest.mark.asyncio
async def test_fetch_order_resting_by_client_id() -> None:
    """Lookup by client_order_id uses the hashed cloid for matching."""
    gw, api = _make_gateway()
    expected_cloid = bot_client_order_id_to_hl_cloid("bot-x")
    api.open_orders.return_value = [
        {"coin": "BTC", "oid": 1, "origSz": "0.001", "sz": "0.001", "cloid": expected_cloid}
    ]
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="bot-x")
    assert snap.status is OrderStatus.OPEN


@pytest.mark.asyncio
async def test_fetch_order_filled_via_fills() -> None:
    """Not in open_orders -> search user_fills, aggregate to FILLED snapshot."""
    gw, api = _make_gateway()
    api.open_orders.return_value = []
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 12345, "sz": "0.0005", "px": "50000", "fee": "0.0125", "time": 1_000_000_000},
        {"coin": "BTC", "oid": 12345, "sz": "0.0005", "px": "50002", "fee": "0.0125", "time": 1_000_000_500},
    ]
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.FILLED
    assert snap.filled_quantity.value == Decimal("0.001")
    # VWAP across 2 fills: ((0.0005*50000) + (0.0005*50002)) / 0.001 = 50001
    assert snap.fill_price is not None and snap.fill_price.value == Decimal("50001")
    assert snap.fees_paid.amount == Decimal("0.025")


@pytest.mark.asyncio
async def test_fetch_order_not_found_when_nowhere() -> None:
    """No matching record in either open_orders or user_fills."""
    gw, api = _make_gateway()
    api.open_orders.return_value = []
    api.user_fills.return_value = []
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.NOT_FOUND


# fetch_positions / fetch_balance


@pytest.mark.asyncio
async def test_fetch_positions_translates() -> None:
    gw, api = _make_gateway()
    api.clearinghouse_state.return_value = {
        "assetPositions": [
            {
                "type": "oneWay",
                "position": {
                    "coin": "BTC",
                    "szi": "0.001",
                    "entryPx": "50000",
                    "leverage": {"value": 5},
                    "unrealizedPnl": "0.5",
                },
            }
        ]
    }
    positions = await gw.fetch_positions()
    assert len(positions) == 1
    assert positions[0].symbol == Symbol("BTCUSDT")


@pytest.mark.asyncio
async def test_fetch_balance_translates() -> None:
    gw, api = _make_gateway()
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "100.0", "totalMarginUsed": "20.0"},
        "withdrawable": "70.0",
    }
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == Decimal("100.0")
    assert bal.free_margin.amount == Decimal("70.0")


@pytest.mark.asyncio
async def test_fetch_balance_default_mode_ignores_spot() -> None:
    """Default (non-unified) HL: spot USDC is segregated, can't back perp margin without an explicit
    usdClassTransfer.
    """
    gw, api = _make_gateway(unified_margin=False)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0"},
        "withdrawable": "0.0",
    }
    api.spot_clearinghouse_state.return_value = {"balances": [{"coin": "USDC", "total": "100.0", "hold": "0.0"}]}
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == 0
    assert bal.free_margin.amount == 0
    # The spot read should not even fire in non-unified mode (it'd waste a
    # round-trip per balance refresh).
    api.spot_clearinghouse_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_balance_unified_mode_adds_spot_usdc() -> None:
    """Unified-margin HL: spot USDC auto-backs perp; gateway must surface it as free_margin so the bot
    sees actual collateral.
    """
    gw, api = _make_gateway(unified_margin=True)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0"},
        "withdrawable": "0.0",
    }
    api.spot_clearinghouse_state.return_value = {"balances": [{"coin": "USDC", "total": "11.483346", "hold": "0.0"}]}
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == Decimal("11.483346")
    assert bal.free_margin.amount == Decimal("11.483346")
    assert bal.used_margin.amount == 0


@pytest.mark.asyncio
async def test_fetch_balance_unified_mode_sums_perp_plus_spot() -> None:
    """When perp already has equity (open positions in PnL), unified free_margin = perp_free +
    spot_USDC.
    """
    gw, api = _make_gateway(unified_margin=True)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "50.0", "totalMarginUsed": "10.0"},
        "withdrawable": "40.0",
    }
    api.spot_clearinghouse_state.return_value = {"balances": [{"coin": "USDC", "total": "11.5", "hold": "0.0"}]}
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == Decimal("61.5")  # 50 + 11.5
    assert bal.free_margin.amount == Decimal("51.5")  # 40 + 11.5
    assert bal.used_margin.amount == Decimal("10.0")


@pytest.mark.asyncio
async def test_fetch_balance_unified_mode_no_usdc_short_circuits() -> None:
    """If spot has no USDC entry (zero-balance account, or only holding other tokens), skip the
    addition rather than constructing a no-op duplicate Balance.
    """
    gw, api = _make_gateway(unified_margin=True)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "50.0", "totalMarginUsed": "10.0"},
        "withdrawable": "40.0",
    }
    api.spot_clearinghouse_state.return_value = {"balances": []}
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == Decimal("50.0")
    assert bal.free_margin.amount == Decimal("40.0")


@pytest.mark.asyncio
async def test_fetch_balance_unified_skips_non_usdc_balances() -> None:
    """spotClearinghouseState may list multiple tokens (PURR, USDE, etc.)."""
    gw, api = _make_gateway(unified_margin=True)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0"},
        "withdrawable": "0.0",
    }
    api.spot_clearinghouse_state.return_value = {
        "balances": [
            {"coin": "PURR", "total": "100.0"},  # non-USDC, skip
            {"coin": "USDE", "total": "5.0"},  # non-USDC, skip
            {"coin": "USDC", "total": "3.5"},
        ]
    }
    bal = await gw.fetch_balance()
    assert bal.free_margin.amount == Decimal("3.5")


# set_leverage


@pytest.mark.asyncio
async def test_set_leverage_cross_default() -> None:
    gw, api = _make_gateway()
    res = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=10)
    api.update_leverage.assert_awaited_once_with(asset_index=0, leverage=10, is_cross=True)
    assert res.ok
    assert res.accepted == 10


@pytest.mark.asyncio
async def test_set_leverage_isolated() -> None:
    gw, api = _make_gateway()
    await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5, margin_mode="isolated")
    assert api.update_leverage.call_args.kwargs["is_cross"] is False


@pytest.mark.asyncio
async def test_set_leverage_rejected_returns_error() -> None:
    gw, api = _make_gateway()
    api.update_leverage.side_effect = HyperliquidAPIError("leverage too high")
    res = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=100)
    assert not res.ok
    assert res.accepted == 0
    assert res.error is not None and "leverage too high" in res.error


@pytest.mark.parametrize(
    "msg",
    [
        "leverage not modified",
        "no change required",
        "no need to change",
        "already at this leverage",
        "same value provided",
    ],
)
@pytest.mark.asyncio
async def test_set_leverage_idempotent_phrases_treated_as_success(msg: str) -> None:
    """Preemptive whitelist for HL set_leverage returning an error when the requested value matches the
    current setting.
    """
    gw, api = _make_gateway()
    api.update_leverage.side_effect = HyperliquidAPIError(msg)
    res = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)
    assert res.ok
    assert res.accepted == 5
    assert res.error is None


@pytest.mark.asyncio
async def test_set_leverage_unknown_symbol() -> None:
    from bot.infrastructure.exchanges.hyperliquid.api import AssetNotFoundError

    gw, api = _make_gateway()
    api.asset_index.side_effect = AssetNotFoundError("unknown 'FAKE'")
    res = await gw.set_leverage(symbol=Symbol("FAKEUSDT"), leverage=5)
    assert res.accepted == 0
    assert res.error is not None


# fetch_order_fees


@pytest.mark.asyncio
async def test_fetch_order_fees_sums_matching_fills() -> None:
    gw, api = _make_gateway()
    expected_cloid = bot_client_order_id_to_hl_cloid("bot-xyz")
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 1, "cloid": expected_cloid, "fee": "0.025"},
        {"coin": "BTC", "oid": 1, "cloid": expected_cloid, "fee": "0.015"},
        {"coin": "BTC", "oid": 2, "cloid": "other", "fee": "1.0"},  # different order
        {"coin": "ETH", "oid": 1, "cloid": expected_cloid, "fee": "9.9"},  # different coin
    ]
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="bot-xyz")
    assert fee is not None
    assert fee.amount == Decimal("0.040")


@pytest.mark.asyncio
async def test_fetch_order_fees_matches_by_oid_when_provided() -> None:
    """Caller can pass exchange_order_id; both oid and cloid match are accepted."""
    gw, api = _make_gateway()
    api.user_fills.return_value = [{"coin": "BTC", "oid": 12345, "cloid": "wrong", "fee": "0.1"}]
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="bot-xyz", exchange_order_id="12345")
    assert fee is not None and fee.amount == Decimal("0.1")


@pytest.mark.asyncio
async def test_fetch_order_fees_no_match_returns_none() -> None:
    gw, api = _make_gateway()
    api.user_fills.return_value = []
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="bot-xyz")
    assert fee is None


@pytest.mark.asyncio
async def test_fetch_order_fees_empty_client_id() -> None:
    gw, api = _make_gateway()
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="   ")
    assert fee is None
    api.user_fills.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_order_fees_passes_start_time() -> None:
    """``placed_at_ms - 60000`` is forwarded so user_fills window stays narrow."""
    gw, api = _make_gateway()
    expected_cloid = bot_client_order_id_to_hl_cloid("c")
    api.user_fills.return_value = [{"coin": "BTC", "oid": 1, "cloid": expected_cloid, "fee": "0.01"}]
    await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="c", placed_at_ms=1_000_000_000)
    assert api.user_fills.call_args.kwargs["start_time_ms"] == 999_940_000


@pytest.mark.asyncio
async def test_fetch_order_fees_api_error_returns_none() -> None:
    """Transport failure -> None (caller falls back to FeeProvider estimate)."""
    gw, api = _make_gateway()
    api.user_fills.side_effect = HyperliquidAPIError("Rate limited")
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="x")
    assert fee is None


# get_funding_payment_since


@pytest.mark.asyncio
async def test_get_funding_payment_since_aggregates() -> None:
    """Find reference oid in fills -> take its time -> sum funding deltas."""
    gw, api = _make_gateway()
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 12345, "time": 1_000_000_000_000},
    ]
    api.user_funding_since.return_value = [
        {"delta": {"coin": "BTC", "usdc": "-0.5"}},
        {"delta": {"coin": "BTC", "usdc": "1.2"}},
        {"delta": {"coin": "ETH", "usdc": "100"}},  # other symbol - ignored
    ]
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="12345")
    assert money.amount == Decimal("0.7")
    api.user_funding_since.assert_awaited_once_with(start_time_ms=1_000_000_000_000)


@pytest.mark.asyncio
async def test_get_funding_payment_since_unknown_ref_zero() -> None:
    """Reference oid not in user_fills -> return zero (defensive)."""
    gw, api = _make_gateway()
    api.user_fills.return_value = []
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="999")
    assert money.amount == 0
    api.user_funding_since.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_funding_payment_since_empty_ref_zero() -> None:
    """Empty/whitespace ref id -> zero, no api calls."""
    gw, api = _make_gateway()
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="  ")
    assert money.amount == 0
    api.user_fills.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_funding_payment_since_skips_wrong_coin() -> None:
    """Fills for OTHER coins are skipped during ref-time lookup so we don't accidentally match a
    same-oid fill on a different symbol.
    """
    gw, api = _make_gateway()
    api.user_fills.return_value = [
        {"coin": "ETH", "oid": 12345, "time": 999},  # right oid wrong coin
        {"coin": "BTC", "oid": 12345, "time": 1_000_000_000_000},
    ]
    api.user_funding_since.return_value = [{"delta": {"coin": "BTC", "usdc": "0.5"}}]
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="12345")
    assert money.amount == Decimal("0.5")
    # Confirms we used the BTC fill's time, not ETH's.
    api.user_funding_since.assert_awaited_once_with(start_time_ms=1_000_000_000_000)


@pytest.mark.asyncio
async def test_get_funding_payment_since_skips_fill_with_other_oid() -> None:
    gw, api = _make_gateway()
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 99999, "time": 999},  # right coin, wrong oid
    ]
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="12345")
    assert money.amount == 0


@pytest.mark.asyncio
async def test_get_funding_payment_since_matched_fill_missing_time() -> None:
    """Right oid but ``time`` field missing -> don't set ref_time_ms, keep iterating (covers branch
    where t is None).
    """
    gw, api = _make_gateway()
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 12345},  # match but no time field
    ]
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="12345")
    assert money.amount == 0
    api.user_funding_since.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_funding_payment_since_skips_non_dict_delta() -> None:
    """``delta`` field absent or non-dict on a funding row -> skip rather than crash."""
    gw, api = _make_gateway()
    api.user_fills.return_value = [{"coin": "BTC", "oid": 1, "time": 1_000_000}]
    api.user_funding_since.return_value = [
        {"delta": None},  # malformed
        {"delta": {"coin": "BTC", "usdc": "1.0"}},
    ]
    money = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="1")
    assert money.amount == Decimal("1.0")


@pytest.mark.asyncio
async def test_get_funding_payment_since_opened_at_is_primary() -> None:
    from datetime import UTC, datetime

    gw, api = _make_gateway()
    opened = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)
    opened_ms = int(opened.timestamp() * 1000)
    api.user_funding_since.return_value = [
        {"delta": {"coin": "BTC", "usdc": "-0.5"}},
        {"delta": {"coin": "BTC", "usdc": "1.2"}},
    ]
    money = await gw.get_funding_payment_since(
        symbol=Symbol("BTCUSDT"),
        since_exchange_order_id="12345",
        position_opened_at=opened,
    )
    assert money.amount == Decimal("0.7")
    api.user_fills.assert_not_awaited()
    api.user_funding_since.assert_awaited_once_with(start_time_ms=opened_ms)


# fetch_order branch coverage


@pytest.mark.asyncio
async def test_fetch_order_filled_with_missing_fee_and_time() -> None:
    """Aggregate over a fill missing fee/time fields - covers the None-guard branches in
    ``_filled_snapshot_from_fills``.
    """
    gw, api = _make_gateway()
    api.open_orders.return_value = []
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 12345, "sz": "0.001", "px": "50000"},  # no fee, no time
    ]
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.FILLED
    assert snap.filled_quantity.value == Decimal("0.001")
    assert snap.fees_paid.amount == 0
    assert snap.filled_at is None


# fetch_order coverage edges


@pytest.mark.asyncio
async def test_fetch_order_skips_other_coin_in_open_orders() -> None:
    """Open orders may include other symbols' orders (HL returns all resting); coin filter ensures we
    only consider matches for our requested symbol before checking oid/cloid.
    """
    gw, api = _make_gateway()
    api.open_orders.return_value = [
        {"coin": "ETH", "oid": 12345, "origSz": "1", "sz": "1", "cloid": "0xabc"},  # other coin, same oid
        {"coin": "BTC", "oid": 99999, "origSz": "1", "sz": "1"},  # right coin, different oid
    ]
    api.user_fills.return_value = []
    snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="12345")
    assert snap.status is OrderStatus.NOT_FOUND


# place_order coverage edges


@pytest.mark.asyncio
async def test_place_order_unknown_response_shape_rejected() -> None:
    """If HL returns ``{"status":"ok"}`` with no data.statuses (rare on /exchange but possible for some
    action types), gateway maps to REJECTED rather than blindly returning OPEN.
    """
    gw, api = _make_gateway()
    api.place_order.return_value = {"status": "ok", "response": {}}
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.REJECTED


@pytest.mark.asyncio
async def test_place_order_no_response_field_rejected() -> None:
    """Missing ``response`` entirely (some action types return a bare ``{"status":"ok"}``) still maps
    to REJECTED - no statuses, no success info we can use to build an OrderResult.
    """
    gw, api = _make_gateway()
    api.place_order.return_value = {"status": "ok"}
    result = await gw.place_order(_btc_limit_buy())
    assert result.status is OrderStatus.REJECTED


# fetch_order_fees coverage edges


@pytest.mark.asyncio
async def test_fetch_order_fees_skips_fill_with_none_fee() -> None:
    """HL may return a fill with ``fee=null`` during settlement; skip such entries rather than crashing
    on Decimal(None).
    """
    gw, api = _make_gateway()
    expected_cloid = bot_client_order_id_to_hl_cloid("c")
    api.user_fills.return_value = [
        {"coin": "BTC", "oid": 1, "cloid": expected_cloid, "fee": None},
        {"coin": "BTC", "oid": 1, "cloid": expected_cloid, "fee": "0.025"},
    ]
    fee = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="c")
    assert fee is not None
    assert fee.amount == Decimal("0.025")


@pytest.mark.asyncio
async def test_fetch_balance_unified_mode_keeps_the_maintenance_margin() -> None:
    """Adding spot USDC to equity must not drop the venue's maintenance figure."""
    gw, api = _make_gateway(unified_margin=True)
    api.clearinghouse_state.return_value = {
        "marginSummary": {"accountValue": "50.0", "totalMarginUsed": "10.0"},
        "withdrawable": "40.0",
        "crossMaintenanceMarginUsed": "2.5",
    }
    api.spot_clearinghouse_state.return_value = {"balances": [{"coin": "USDC", "total": "11.5", "hold": "0.0"}]}
    bal = await gw.fetch_balance()
    assert bal.total_equity.amount == Decimal("61.5")
    assert bal.maintenance_margin is not None
    assert bal.maintenance_margin.amount == Decimal("2.5")


def _btc_ioc_buy(order_type: OrderType = OrderType.LIMIT) -> OrderRequest:
    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=HYPERLIQUID_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=order_type,
        limit_price=Price(Decimal("50000")),
        time_in_force=OrderTimeInForce.IOC,
    )


_HL_NO_MATCH = "Order could not immediately match against any resting orders. asset=0"


@pytest.mark.asyncio
async def test_ioc_that_finds_no_liquidity_is_cancelled_not_rejected() -> None:
    """The book saying "nothing inside your price" is the cap refusing the tail - counted apart from
    the venue refusing the order.
    """
    gw, api = _make_gateway()
    api.place_order.return_value = _error_response(_HL_NO_MATCH)

    result = await gw.place_order(_btc_ioc_buy())

    assert result.status is OrderStatus.CANCELLED
    assert result.filled_quantity.value == 0
    assert result.fill_price is None
    assert result.reject_detail is not None and "could not immediately match" in result.reject_detail


@pytest.mark.asyncio
async def test_ioc_with_any_other_error_stays_rejected() -> None:
    gw, api = _make_gateway()
    api.place_order.return_value = _error_response("Insufficient margin to place order")

    result = await gw.place_order(_btc_ioc_buy())

    assert result.status is OrderStatus.REJECTED


@pytest.mark.asyncio
async def test_market_with_the_no_match_error_keeps_the_legacy_rejection() -> None:
    """Only an explicit IOC LIMIT reads the no-match as a cap refusal; the gateway-priced MARKET path
    is unchanged.
    """
    gw, api = _make_gateway()
    api.place_order.return_value = _error_response(_HL_NO_MATCH)

    result = await gw.place_order(_btc_ioc_buy(order_type=OrderType.MARKET))

    assert result.status is OrderStatus.REJECTED
