"""Mock-based unit tests for CcxtLiveGateway."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderStatus,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.ccxt_live_gateway import CcxtLiveGateway


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _fake_ccxt_order(
    *,
    status: str = "closed",
    filled: float = 0.1,
    amount: float = 0.1,
    fill_price: float = 60000.0,
    client_order_id: str = "cli-1",
    exchange_order_id: str = "ex-1",
) -> dict[str, Any]:
    return {
        "id": exchange_order_id,
        "clientOrderId": client_order_id,
        "symbol": "BTC/USDT:USDT",
        "status": status,
        "amount": amount,
        "filled": filled,
        "average": fill_price,
        "price": fill_price,
        "timestamp": int(ANCHOR.timestamp() * 1000),
        "lastUpdateTimestamp": int(ANCHOR.timestamp() * 1000),
        "fee": {"cost": 3.0, "currency": "USDT"},
    }


def _fake_ccxt_open_order(**overrides: Any) -> dict[str, Any]:
    """Order response representing accepted-but-not-yet-filled."""
    defaults: dict[str, Any] = {"status": "open", "filled": 0.0, "fill_price": 0.0}
    defaults.update(overrides)
    return _fake_ccxt_order(**defaults)


def _make_gateway(
    client: Any = None,
    *,
    exchange: Exchange | None = None,
    fill_poll_timeout_sec: float = 0.1,
    fill_poll_interval_sec: float = 0.001,
    contract_size: float = 1.0,
) -> CcxtLiveGateway:
    """Gateway with fast polling defaults for tests."""
    if client is None:
        client = AsyncMock()
    # client.market is a SYNCHRONOUS method on ccxt async clients.
    client.market = MagicMock(return_value={"contractSize": contract_size})
    # price_to_precision is also synchronous on ccxt async clients.
    client.price_to_precision = MagicMock(side_effect=lambda _symbol, price: str(price))
    return CcxtLiveGateway(
        exchange=exchange or Exchange("binance"),
        client=client,
        fill_poll_timeout_sec=fill_poll_timeout_sec,
        fill_poll_interval_sec=fill_poll_interval_sec,
    )


def _req(
    *,
    side: Side = Side.LONG,
    quantity: str = "0.1",
    client_order_id: str | None = "cli-1",
    order_type: OrderType = OrderType.MARKET,
    reduce_only: bool = False,
    limit_price: str | None = None,
    post_only: bool = False,
) -> OrderRequest:
    # LIMIT orders now require limit_price (enforced in __post_init__).
    if order_type is OrderType.LIMIT and limit_price is None:
        limit_price = "60000"
    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("binance"),
        side=side,
        quantity=Quantity(Decimal(quantity)),
        order_type=order_type,
        limit_price=Price(Decimal(limit_price)) if limit_price is not None else None,
        client_order_id=client_order_id,
        reduce_only=reduce_only,
        post_only=post_only,
    )


# place_order - happy paths + existing behaviors


class TestPlaceOrder:
    @pytest.mark.asyncio
    async def test_happy_path_returns_filled_result(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        result = await gw.place_order(_req())

        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("60000.0"))
        assert result.filled_quantity.value == Decimal("0.1")
        assert result.fees_paid.amount == Decimal("3.0")
        assert result.exchange_order_id == "ex-1"

    @pytest.mark.asyncio
    async def test_passes_client_order_id_as_new_client_order_id(self) -> None:
        """Binance-family exchanges expect `newClientOrderId` in params."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_req(client_order_id="my-uuid-1"))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"] == {"newClientOrderId": "my-uuid-1"}

    @pytest.mark.asyncio
    async def test_okx_clOrdId_is_sanitized(self) -> None:  # noqa: N802
        """OKX rejects dashes in clOrdId; gateway must strip them before submit."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("okx"))

        uuid_in = "8fc8e2c5-cdf8-4c13-9a07-45cbf6d9dbd6"  # pragma: allowlist secret
        expected_hex = "8fc8e2c5cdf84c139a0745cbf6d9dbd6"  # pragma: allowlist secret
        await gw.place_order(_req(client_order_id=uuid_in))

        kwargs = client.create_order.await_args.kwargs
        # OKX-specific params now include both clOrdId (sanitized from the
        # input UUID) and posSide ("long" for the default LONG side in _req).
        assert kwargs["params"]["clOrdId"] == expected_hex
        assert kwargs["params"]["posSide"] == "long"

    @pytest.mark.asyncio
    async def test_okx_posSide_for_short_side(self) -> None:  # noqa: N802
        """OKX hedge mode requires posSide on every order; gateway sets it based on the leg side."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("okx"))

        await gw.place_order(_req(side=Side.SHORT, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"]["posSide"] == "short"

    @pytest.mark.asyncio
    async def test_binance_does_not_get_posSide(self) -> None:  # noqa: N802
        """posSide is OKX-specific; Binance must not receive it."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)  # default = binance

        await gw.place_order(_req(side=Side.SHORT, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert "posSide" not in kwargs["params"]

    @pytest.mark.asyncio
    async def test_okx_amount_divided_by_contract_size(self) -> None:
        """OKX takes amount in CONTRACTS, not tokens."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("okx"), contract_size=10.0)

        await gw.place_order(_req(quantity="8675", client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["amount"] == 867.5

    @pytest.mark.asyncio
    async def test_okx_filled_quantity_multiplied_by_contract_size(self) -> None:
        """OKX returns filled_quantity in CONTRACTS; gateway must convert back to tokens so the rest of
        the bot (Position, PnL, persistence) sees consistent units across exchanges.
        """
        client = AsyncMock()
        # CCXT returns the filled order with amount in contracts (867)
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(filled=867))
        gw = _make_gateway(client, exchange=Exchange("okx"), contract_size=10.0)

        result = await gw.place_order(_req(quantity="8670", client_order_id=None))

        # Bot side should see 8670 tokens, not 867 contracts
        assert result.filled_quantity.value == Decimal("8670")

    @pytest.mark.asyncio
    async def test_binance_amount_passed_through_unchanged(self) -> None:
        """Binance USDT-margined perps use 1:1 token-to-contract; amount must not be divided."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)  # default = binance, contract_size=1

        await gw.place_order(_req(quantity="100", client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["amount"] == 100.0

    @pytest.mark.asyncio
    async def test_okx_close_long_keeps_posSide_long(self) -> None:  # noqa: N802
        """Closing a long position: order side=SHORT (sell to flatten) but posSide stays 'long' because
        we're reducing the long bucket in OKX's hedge mode.
        """
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("okx"))

        await gw.place_order(_req(side=Side.SHORT, reduce_only=True, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"]["posSide"] == "long"
        assert kwargs["params"]["reduceOnly"] is True

    @pytest.mark.asyncio
    async def test_okx_close_short_keeps_posSide_short(self) -> None:  # noqa: N802
        """Mirror of above: closing short = order side=LONG (buy to flatten) + posSide='short' (still
        in short bucket).
        """
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("okx"))

        await gw.place_order(_req(side=Side.LONG, reduce_only=True, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"]["posSide"] == "short"
        assert kwargs["params"]["reduceOnly"] is True

    @pytest.mark.asyncio
    async def test_binance_close_gets_reduceOnly(self) -> None:  # noqa: N802
        """Binance also receives reduceOnly on close legs as a safety net against accidental opens."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)  # default = binance

        await gw.place_order(_req(side=Side.SHORT, reduce_only=True, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"]["reduceOnly"] is True
        assert "posSide" not in kwargs["params"]

    @pytest.mark.asyncio
    async def test_open_does_not_get_reduceOnly(self) -> None:  # noqa: N802
        """Opening legs (default reduce_only=False) must not have the param - exchange would reject the
        order ("nothing to reduce").
        """
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_req(side=Side.LONG, client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert "reduceOnly" not in kwargs["params"]

    @pytest.mark.asyncio
    async def test_okx_cancel_uses_same_sanitized_id(self) -> None:
        """fetch/cancel must use the same sanitized form as placement."""
        client = AsyncMock()
        client.cancel_order = AsyncMock(return_value=_fake_ccxt_order(status="canceled", filled=0))
        gw = _make_gateway(client, exchange=Exchange("okx"))

        uuid_in = "8fc8e2c5-cdf8-4c13-9a07-45cbf6d9dbd6"  # pragma: allowlist secret
        expected_hex = "8fc8e2c5cdf84c139a0745cbf6d9dbd6"  # pragma: allowlist secret
        await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            client_order_id=uuid_in,
        )

        kwargs = client.cancel_order.await_args.kwargs
        assert kwargs["params"] == {"clOrdId": expected_hex}

    @pytest.mark.asyncio
    async def test_no_client_order_id_means_empty_params(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(client_order_id=""))
        gw = _make_gateway(client)

        await gw.place_order(_req(client_order_id=None))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"] == {}

    @pytest.mark.asyncio
    async def test_buy_sell_side_translation(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_req(side=Side.LONG))
        assert client.create_order.await_args.kwargs["side"] == "buy"

        await gw.place_order(_req(side=Side.SHORT))
        assert client.create_order.await_args.kwargs["side"] == "sell"

    @pytest.mark.asyncio
    async def test_invalid_order_exception_returns_rejected(self) -> None:
        """Deterministic exchange-level rejection, not an exception leak."""
        import ccxt

        client = AsyncMock()
        client.create_order = AsyncMock(side_effect=ccxt.InvalidOrder("Account has insufficient balance"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req())

        assert result.status is OrderStatus.REJECTED
        assert result.fill_price is None
        assert result.filled_quantity.value == Decimal(0)
        assert result.exchange_order_id is None

    @pytest.mark.asyncio
    async def test_bare_exchange_error_returns_rejected(self) -> None:
        """A venue answering with the PARENT class is still a rejection."""
        import ccxt

        client = AsyncMock()
        client.create_order = AsyncMock(
            side_effect=ccxt.ExchangeError('phemex {"code":11150,"msg":"TE_OI_LIMIT_REDUCE_ONLY","data":null}')
        )
        gw = _make_gateway(client)

        result = await gw.place_order(_req())

        assert result.status is OrderStatus.REJECTED
        assert result.exchange_order_id is None

    @pytest.mark.asyncio
    async def test_transport_errors_propagate(self) -> None:
        """Non-order-level exceptions escape for retry at the wrapper layer."""
        client = AsyncMock()
        client.create_order = AsyncMock(side_effect=TimeoutError("timeout"))
        gw = _make_gateway(client)

        with pytest.raises(TimeoutError):
            await gw.place_order(_req())


class TestPlaceOrderMarketPolling:
    @pytest.mark.asyncio
    async def test_filled_immediately_no_polling(self) -> None:
        """Initial response is FILLED (status=closed, filled==amount) - no poll."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        client.fetch_order = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.FILLED
        client.fetch_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_limit_order_does_not_poll(self) -> None:
        """LIMIT orders shouldn't poll - we accept OPEN as the expected outcome."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock()
        gw = _make_gateway(client)

        await gw.place_order(_req(order_type=OrderType.LIMIT))

        client.fetch_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_open_then_filled_on_poll(self) -> None:
        """MARKET open -> poll -> FILLED (the async-fill fix)."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.FILLED
        assert result.filled_quantity.value == Decimal("0.1")
        client.fetch_order.assert_awaited()
        assert client.fetch_order.await_count == 1

    @pytest.mark.asyncio
    async def test_polling_prefers_exchange_id(self) -> None:
        """fetch_order should use the numeric id from the placement response."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order(exchange_order_id="ex-777"))
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_req(order_type=OrderType.MARKET, client_order_id="cli-abc"))

        call = client.fetch_order.await_args
        assert call.kwargs["id"] == "ex-777"
        assert call.kwargs["params"] == {}

    @pytest.mark.asyncio
    async def test_polling_timeout_returns_last_snapshot(self) -> None:
        """All polls return OPEN -> gateway returns OPEN after timeout."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        gw = _make_gateway(
            client,
            fill_poll_timeout_sec=0.02,
            fill_poll_interval_sec=0.005,
        )

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.OPEN
        assert client.fetch_order.await_count >= 2

    @pytest.mark.asyncio
    async def test_polling_exits_on_not_found(self) -> None:
        """Persistent OrderNotFound -> NOT_FOUND terminal at the deadline."""
        import ccxt

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(side_effect=ccxt.OrderNotFound("no such order"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.NOT_FOUND
        assert client.fetch_order.await_count > 1

    @pytest.mark.asyncio
    async def test_polling_survives_transport_error(self) -> None:
        """TimeoutError during polling -> return last-known, don't propagate."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(side_effect=TimeoutError("poll timed out"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        # Should return the initial OPEN snapshot, not crash
        assert result.status is OrderStatus.OPEN
        assert result.exchange_order_id == "ex-1"

    @pytest.mark.asyncio
    async def test_rejected_skips_polling(self) -> None:
        """ccxt.InvalidOrder short-circuits before polling can kick in."""
        import ccxt

        client = AsyncMock()
        client.create_order = AsyncMock(side_effect=ccxt.InvalidOrder("no"))
        client.fetch_order = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.REJECTED
        client.fetch_order.assert_not_awaited()


class TestFilledWithoutAveragePrice:
    """Binance reduceOnly MARKET close can return FILLED with avgPrice=0 (and MARKET has no limit
    price) -> fill_price=None on a terminal order.
    """

    @pytest.mark.asyncio
    async def test_filled_no_avgprice_repolls_until_price_appears(self) -> None:
        """Immediate FILLED with avgPrice=0 -> re-poll -> price populated."""
        client = AsyncMock()
        # create_order: FILLED (status=closed), filled, but avg=0 and price=0.
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        # fetch_order: same fill, now with a real average price.
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=60000.0))
        client.fetch_my_trades = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET, reduce_only=True))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("60000.0"))
        client.fetch_order.assert_awaited()
        # Price came from the re-poll; trades fallback not needed.
        client.fetch_my_trades.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_filled_no_avgprice_falls_back_to_trades_vwap(self) -> None:
        """avgPrice never populates on re-poll -> derive VWAP from trades."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        # Every re-poll still has no average -> poll exhausts.
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        # Two fills for order ex-1: VWAP = (60000*0.06 + 60010*0.04)/0.1 = 60004.
        client.fetch_my_trades = AsyncMock(
            return_value=[
                {"order": "ex-1", "info": {"orderId": "ex-1"}, "price": 60000.0, "amount": 0.06},
                {"order": "ex-1", "info": {"orderId": "ex-1"}, "price": 60010.0, "amount": 0.04},
            ]
        )
        gw = _make_gateway(client, fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.005)

        result = await gw.place_order(_req(order_type=OrderType.MARKET, reduce_only=True))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("60004"))
        client.fetch_my_trades.assert_awaited()

    @pytest.mark.asyncio
    async def test_filled_no_avgprice_no_matching_trades_stays_none(self) -> None:
        """No trade matches the order id -> price unresolved (None), no crash."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        # Trades belong to a different order.
        client.fetch_my_trades = AsyncMock(
            return_value=[{"order": "other", "info": {"orderId": "other"}, "price": 9.0, "amount": 1.0}]
        )
        gw = _make_gateway(client, fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.005)

        result = await gw.place_order(_req(order_type=OrderType.MARKET, reduce_only=True))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is None

    @pytest.mark.asyncio
    async def test_filled_no_avgprice_trades_transport_error_stays_none(self) -> None:
        """fetch_my_trades raises -> fallback returns None, gateway doesn't crash."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="closed", filled=0.1, fill_price=0.0))
        client.fetch_my_trades = AsyncMock(side_effect=TimeoutError("boom"))
        gw = _make_gateway(client, fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.005)

        result = await gw.place_order(_req(order_type=OrderType.MARKET, reduce_only=True))

        assert result.fill_price is None

    @pytest.mark.asyncio
    async def test_filled_with_avgprice_does_not_touch_trades(self) -> None:
        """Normal FILLED with a real average -> no re-poll, no trades fetch."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())  # avg=60000
        client.fetch_order = AsyncMock()
        client.fetch_my_trades = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.fill_price == Price(Decimal("60000.0"))
        client.fetch_order.assert_not_awaited()
        client.fetch_my_trades.assert_not_awaited()


class TestNeedsFillReconcileHelper:
    def _snap(self, *, status: OrderStatus, filled: str, price: str | None) -> Any:
        from bot.application.dto.order import OrderSnapshot

        return OrderSnapshot(
            client_order_id="c",
            exchange_order_id="e",
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            status=status,
            fill_price=Price(Decimal(price)) if price is not None else None,
            filled_quantity=Quantity(Decimal(filled)),
            fees_paid=Money.zero(),
            filled_at=None,
            observed_at=ANCHOR,
        )

    def test_non_terminal_needs_reconcile(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _needs_fill_reconcile

        assert _needs_fill_reconcile(self._snap(status=OrderStatus.OPEN, filled="0", price=None))

    def test_filled_without_price_needs_reconcile(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _needs_fill_reconcile

        assert _needs_fill_reconcile(self._snap(status=OrderStatus.FILLED, filled="0.1", price=None))

    def test_filled_with_price_does_not(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _needs_fill_reconcile

        assert not _needs_fill_reconcile(self._snap(status=OrderStatus.FILLED, filled="0.1", price="9"))

    def test_terminal_zero_fill_does_not(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _needs_fill_reconcile

        # e.g. CANCELLED with nothing filled - no price to chase.
        assert not _needs_fill_reconcile(self._snap(status=OrderStatus.CANCELLED, filled="0", price=None))


class TestTradeMatchesOrderHelper:
    def test_matches_by_exchange_order_id_top_level(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _trade_matches_order

        t = {"order": "ex-9", "info": {}}
        assert _trade_matches_order(t, exchange_order_id="ex-9", client_order_id=None)

    def test_matches_by_info_orderid(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _trade_matches_order

        t = {"order": None, "info": {"orderId": 12345}}
        assert _trade_matches_order(t, exchange_order_id="12345", client_order_id=None)

    def test_no_match_on_different_id(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _trade_matches_order

        t = {"order": "ex-1", "info": {"orderId": "ex-1"}}
        assert not _trade_matches_order(t, exchange_order_id="ex-2", client_order_id=None)

    def test_fallback_match_by_client_order_id(self) -> None:
        from bot.infrastructure.exchanges.ccxt_live_gateway import _trade_matches_order

        t = {"info": {"clOrdId": "cli-7"}}
        assert _trade_matches_order(t, exchange_order_id=None, client_order_id="cli-7")


# fetch_order


class TestFetchOrder:
    @pytest.mark.asyncio
    async def test_fetch_by_client_id_uses_orig_client_order_id_param(self) -> None:
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="open", filled=0))
        gw = _make_gateway(client)

        await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

        kwargs = client.fetch_order.await_args.kwargs
        assert kwargs["params"] == {"origClientOrderId": "cli-1"}
        assert kwargs["id"] is None
        assert kwargs["symbol"] == "BTC/USDT:USDT"

    @pytest.mark.asyncio
    async def test_fetch_by_exchange_id_passes_id_no_params(self) -> None:
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="ex-1")

        kwargs = client.fetch_order.await_args.kwargs
        assert kwargs["id"] == "ex-1"
        assert kwargs["params"] == {}

    @pytest.mark.asyncio
    async def test_bingx_client_id_lookup_uses_empty_id_placeholder(self) -> None:
        # BingX 109400-rejects requests where ccxt serialised a literal
        # `orderId=None`; the profile placeholder swaps in id="" so the
        # clientOrderID-only lookup (place-timeout recovery) resolves.
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="open", filled=0))
        gw = _make_gateway(client, exchange=Exchange("bingx"))

        await gw.fetch_order(symbol=Symbol("DOGEUSDT"), client_order_id="cli-9")

        kwargs = client.fetch_order.await_args.kwargs
        assert kwargs["id"] == ""
        assert kwargs["params"] == {"clientOrderID": "cli-9"}

    @pytest.mark.asyncio
    async def test_bingx_exchange_id_lookup_keeps_real_id(self) -> None:
        # The placeholder must only kick in on client-id-only lookups.
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("bingx"))

        await gw.fetch_order(symbol=Symbol("DOGEUSDT"), exchange_order_id="ex-7")

        kwargs = client.fetch_order.await_args.kwargs
        assert kwargs["id"] == "ex-7"
        assert kwargs["params"] == {}


class TestScanVenueOrderLookup:
    """Venues whose ccxt class has no fetchOrder (lighter: sendTx returns a tx hash, orders carry no
    queryable id) answer order queries from an open-orders scan matched by the SANITIZED client id
    (lighter coids are deterministic 31-bit ints derived from our UUIDs).
    """

    def _scan_client(self, open_orders: list) -> AsyncMock:
        client = AsyncMock()
        client.has = {"fetchOrder": False}
        client.fetch_order = AsyncMock(side_effect=AssertionError("fetchOrder must not be called"))
        client.fetch_open_orders = AsyncMock(return_value=open_orders)
        return client

    @pytest.mark.asyncio
    async def test_resting_order_found_by_sanitized_coid(self) -> None:
        from bot.infrastructure.exchanges.profiles import profile_for

        raw_coid = "dc70fdf1-a31c-4f8e-8e24-dd3a1ab9197b"
        sanitized = profile_for(Exchange("lighter")).sanitize_client_order_id(raw_coid)
        row = _fake_ccxt_order(status="open", filled=0)
        row["clientOrderId"] = sanitized
        row["id"] = "1407374628506522"
        client = self._scan_client([row])
        gw = _make_gateway(client, exchange=Exchange("lighter"))

        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id=raw_coid)

        assert snap.status is OrderStatus.OPEN
        assert snap.exchange_order_id == "1407374628506522"
        client.fetch_open_orders.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_order_is_not_found_not_a_raise(self) -> None:
        client = self._scan_client([])
        gw = _make_gateway(client, exchange=Exchange("lighter"))
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="ghost")
        assert snap.status is OrderStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_match_by_exchange_id_too(self) -> None:
        row = _fake_ccxt_order(status="open", filled=0)
        row["id"] = "777"
        client = self._scan_client([row])
        gw = _make_gateway(client, exchange=Exchange("lighter"))
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), exchange_order_id="777")
        assert snap.status is OrderStatus.OPEN

    @pytest.mark.asyncio
    async def test_market_place_skips_fetch_order_poll(self) -> None:
        # create returns id=None/status=None (tx receipt); the poll would spin
        # on NotSupported - it must be skipped so position-delta resolution
        # (profile-flagged) gets the budget instead.
        client = self._scan_client([])
        order = _fake_ccxt_order(status=None, filled=0)
        order["id"] = None
        client.create_order = AsyncMock(return_value=order)
        client.fetch_order_book = AsyncMock(return_value={"bids": [[0.9, 10]], "asks": [[1.0, 10]]})
        client.price_to_precision = lambda symbol, price: f"{price:.4f}"
        # position-delta pre/post reads: flat -> long 29 (fill proof)
        client.fetch_positions = AsyncMock(
            side_effect=[
                [],
                [{"symbol": "BTC/USDT:USDT", "contracts": 29.0, "side": "long", "entryPrice": 1.0, "info": {}}],
            ]
        )
        gw = _make_gateway(client, exchange=Exchange("lighter"))

        from bot.application.dto.order import OrderRequest, OrderType
        from bot.domain.value_objects.money import Quantity
        from bot.domain.value_objects.side import Side

        result = await gw.place_order(
            OrderRequest(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("lighter"),
                side=Side.LONG,
                quantity=Quantity(Decimal("29")),
                order_type=OrderType.MARKET,
                client_order_id="cli-1",
            )
        )

        client.fetch_order.assert_not_awaited()
        assert result.status is OrderStatus.FILLED
        assert result.filled_quantity == Quantity(Decimal("29"))

    @pytest.mark.asyncio
    async def test_cancel_on_scan_venue_reports_post_cancel_state(self) -> None:
        client = self._scan_client([])
        client.cancel_order = AsyncMock(return_value={"info": {}, "id": None, "status": None})
        gw = _make_gateway(client, exchange=Exchange("lighter"))

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-9")

        assert snap.status is OrderStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_order_not_found_returns_not_found_snapshot(self) -> None:
        import ccxt

        client = AsyncMock()
        client.fetch_order = AsyncMock(side_effect=ccxt.OrderNotFound("no such order"))
        gw = _make_gateway(client)

        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="ghost")

        assert snap.status is OrderStatus.NOT_FOUND
        assert snap.client_order_id == "ghost"

    @pytest.mark.asyncio
    async def test_transport_errors_propagate(self) -> None:
        client = AsyncMock()
        client.fetch_order = AsyncMock(side_effect=TimeoutError("t"))
        gw = _make_gateway(client)

        with pytest.raises(TimeoutError):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

    @pytest.mark.asyncio
    async def test_requires_one_id(self) -> None:
        client = AsyncMock()
        gw = _make_gateway(client)
        with pytest.raises(ValueError, match="either"):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"))


# cancel_order


class TestCancelOrder:
    @pytest.mark.asyncio
    async def test_cancel_by_client_id(self) -> None:
        client = AsyncMock()
        client.cancel_order = AsyncMock(return_value=_fake_ccxt_order(status="canceled", filled=0))
        gw = _make_gateway(client)

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

        assert snap.status is OrderStatus.CANCELLED
        kwargs = client.cancel_order.await_args.kwargs
        assert kwargs["params"] == {"origClientOrderId": "cli-1"}

    @pytest.mark.asyncio
    async def test_cancel_by_exchange_id(self) -> None:
        client = AsyncMock()
        client.cancel_order = AsyncMock(return_value=_fake_ccxt_order(status="canceled", filled=0))
        gw = _make_gateway(client)

        await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="ex-1")

        kwargs = client.cancel_order.await_args.kwargs
        assert kwargs["id"] == "ex-1"

    @pytest.mark.asyncio
    async def test_cancel_filled_race_returns_filled(self) -> None:
        """If the order filled before cancel landed, CCXT returns the filled order."""
        client = AsyncMock()
        client.cancel_order = AsyncMock(return_value=_fake_ccxt_order())  # status=closed
        gw = _make_gateway(client)

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

        assert snap.status is OrderStatus.FILLED

    @pytest.mark.asyncio
    async def test_cancel_not_found_returns_not_found(self) -> None:
        import ccxt

        client = AsyncMock()
        client.cancel_order = AsyncMock(side_effect=ccxt.OrderNotFound("no such"))
        gw = _make_gateway(client)

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="ghost")

        assert snap.status is OrderStatus.NOT_FOUND


# fetch_positions


class TestFetchPositions:
    @pytest.mark.asyncio
    async def test_empty_list(self) -> None:
        client = AsyncMock()
        client.fetch_positions = AsyncMock(return_value=[])
        gw = _make_gateway(client)

        assert await gw.fetch_positions() == []

    @pytest.mark.asyncio
    async def test_filters_flat_positions(self) -> None:
        client = AsyncMock()
        client.fetch_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "BTC/USDT:USDT",
                    "side": "long",
                    "contracts": 0.1,
                    "entryPrice": 60000,
                    "markPrice": 60100,
                    "unrealizedPnl": 10,
                    "leverage": 3,
                },
                {
                    "symbol": "ETH/USDT:USDT",
                    "side": "long",
                    "contracts": 0,  # flat
                    "entryPrice": 0,
                    "markPrice": 0,
                    "unrealizedPnl": 0,
                    "leverage": 1,
                },
            ]
        )
        gw = _make_gateway(client)

        positions = await gw.fetch_positions()
        assert len(positions) == 1
        assert str(positions[0].symbol) == "BTCUSDT"

    @pytest.mark.asyncio
    async def test_okx_contracts_become_tokens(self) -> None:
        """okx RAVE: ctVal=10, 65.9 contracts on the venue == 659 RAVE in the DB."""
        client = AsyncMock()
        client.fetch_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "RAVE/USDT:USDT",
                    "side": "short",
                    "contracts": 65.9,
                    "contractSize": 10,
                    "entryPrice": 0.5,
                    "markPrice": 0.51,
                    "unrealizedPnl": -1,
                    "leverage": 3,
                },
            ]
        )
        gw = _make_gateway(client, exchange=Exchange("okx"), contract_size=10)

        (pos,) = await gw.fetch_positions()
        assert pos.quantity.value == Decimal("-659.0")

    @pytest.mark.asyncio
    async def test_contract_size_falls_back_to_market_table(self) -> None:
        client = AsyncMock()
        client.fetch_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "ENJ/USDT:USDT",
                    "side": "long",
                    "contracts": 869,
                    "entryPrice": 0.1,
                    "markPrice": 0.1,
                    "unrealizedPnl": 0,
                    "leverage": 3,
                },
            ]
        )
        gw = _make_gateway(client, exchange=Exchange("okx"), contract_size=10)

        (pos,) = await gw.fetch_positions()
        assert pos.quantity.value == Decimal("8690")
        client.market.assert_called_once_with("ENJ/USDT:USDT")

    @pytest.mark.asyncio
    async def test_token_venues_pass_contracts_through(self) -> None:
        client = AsyncMock()
        client.fetch_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "BTC/USDT:USDT",
                    "side": "long",
                    "contracts": 0.1,
                    "contractSize": 1,
                    "entryPrice": 60000,
                    "markPrice": 60100,
                    "unrealizedPnl": 10,
                    "leverage": 3,
                },
            ]
        )
        gw = _make_gateway(client)

        (pos,) = await gw.fetch_positions()
        assert pos.quantity.value == Decimal("0.1")


# fetch_balance


class TestFetchBalance:
    @pytest.mark.asyncio
    async def test_returns_usdt_equity(self) -> None:
        client = AsyncMock()
        client.fetch_balance = AsyncMock(
            return_value={
                "total": {"USDT": 2500.5},
                "used": {"USDT": 800},
                "free": {"USDT": 1700.5},
            }
        )
        gw = _make_gateway(client)

        bal = await gw.fetch_balance()
        assert bal.total_equity.amount == Decimal("2500.5")
        assert bal.used_margin.amount == Decimal("800")
        assert bal.free_margin.amount == Decimal("1700.5")


# get_quote


class TestGetQuote:
    @pytest.mark.asyncio
    async def test_returns_bid_ask_from_ticker(self) -> None:
        client = AsyncMock()
        client.fetch_ticker = AsyncMock(
            return_value={
                "bid": 59999.5,
                "ask": 60000.5,
                "bidVolume": 2.5,
                "askVolume": 3.1,
            }
        )
        gw = _make_gateway(client)

        q = await gw.get_quote(Symbol("BTCUSDT"))
        assert q.bid.value == Decimal("59999.5")
        assert q.ask.value == Decimal("60000.5")
        assert q.bid_quantity.value == Decimal("2.5")

    @pytest.mark.asyncio
    async def test_falls_back_to_last_when_bbo_missing(self) -> None:
        client = AsyncMock()
        client.fetch_ticker = AsyncMock(return_value={"bid": None, "ask": None, "last": 60000.0})
        gw = _make_gateway(client)

        q = await gw.get_quote(Symbol("BTCUSDT"))
        assert q.bid.value == Decimal("60000.0")
        assert q.ask.value == Decimal("60000.0")


# funding payment


class TestFundingPayment:
    @pytest.mark.asyncio
    async def test_empty_reference_id_returns_zero_without_query(self) -> None:
        """Empty/whitespace reference id -> skip API call, return zero."""
        from bot.domain.value_objects.money import Money

        client = AsyncMock()
        client.fetch_funding_history = AsyncMock()
        gw = _make_gateway(client)

        for bad_id in ("", "   "):
            result = await gw.get_funding_payment_since(
                symbol=Symbol("BTCUSDT"),
                since_exchange_order_id=bad_id,
            )
            assert result == Money.zero()

        client.fetch_funding_history.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_uses_order_timestamp_as_lower_bound(self) -> None:
        """Funding history is queried with `since` = the reference order's timestamp, not a fixed 7-day
        window.
        """
        from bot.domain.value_objects.money import Money

        order_ts_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(
            return_value=[
                {"timestamp": order_ts_ms + 3_600_000, "amount": "0.5"},
                {"timestamp": order_ts_ms + 7_200_000, "amount": "0.7"},
            ],
        )
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )

        assert result == Money(Decimal("1.2"))
        client.fetch_order.assert_awaited_once_with("ord-1", "BTC/USDT:USDT", params={})
        # First page anchored at the order timestamp; the second call is the
        # trailing confirmation page (all-dup -> stop), not double-counting.
        assert client.fetch_funding_history.await_args_list[0].args == ("BTC/USDT:USDT",)
        assert client.fetch_funding_history.await_args_list[0].kwargs == {"since": order_ts_ms, "limit": 100}
        assert client.fetch_funding_history.await_count == 2

    @pytest.mark.asyncio
    async def test_drops_events_strictly_before_order_timestamp(self) -> None:
        """If the venue includes events at exactly `since` (or earlier as a paging artefact), drop
        anything strictly before order timestamp.
        """
        from bot.domain.value_objects.money import Money

        order_ts_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(
            return_value=[
                {"timestamp": order_ts_ms - 1_000, "amount": "999"},  # before - must be dropped
                {"timestamp": order_ts_ms, "amount": "0.3"},  # at boundary - kept
                {"timestamp": order_ts_ms + 60_000, "amount": "0.4"},
            ],
        )
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money(Decimal("0.7"))

    @pytest.mark.asyncio
    async def test_order_not_found_returns_zero(self) -> None:
        """Order id not on the exchange - return zero rather than guess."""
        import ccxt

        from bot.domain.value_objects.money import Money

        client = AsyncMock()
        client.fetch_order = AsyncMock(side_effect=ccxt.OrderNotFound("missing"))
        client.fetch_funding_history = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-stale",
        )
        assert result == Money.zero()
        client.fetch_funding_history.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bybit_funding_amount_sign_is_negated(self) -> None:
        """Bybit's ccxt parser returns amount=execFee (cost-signed: positive = paid, negative =
        credited).
        """
        from bot.domain.value_objects.money import Money

        order_ts_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        # ccxt reports execFee-as-amount: negative => the account was credited.
        client.fetch_funding_history = AsyncMock(
            return_value=[
                {"timestamp": order_ts_ms + 3_600_000, "amount": "-3.0275"},
                {"timestamp": order_ts_ms + 7_200_000, "amount": "-9.6085"},
                {"timestamp": order_ts_ms + 10_800_000, "amount": "-10.03"},
            ],
        )
        gw = _make_gateway(client, exchange=Exchange("bybit"))

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        # received-positive: the three credits sum to +22.666 in the ledger.
        assert result == Money(Decimal("22.666"))

    @pytest.mark.asyncio
    async def test_binance_funding_amount_sign_is_identity(self) -> None:
        """Binance/okx report funding `amount` already received-positive, so the gateway must not
        perturb their sign (pinned by live audits).
        """
        from bot.domain.value_objects.money import Money

        order_ts_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(
            return_value=[{"timestamp": order_ts_ms + 3_600_000, "amount": "1.25"}],
        )
        gw = _make_gateway(client)  # default = binance

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money(Decimal("1.25"))

    @pytest.mark.asyncio
    async def test_paginates_beyond_one_page(self, monkeypatch) -> None:
        """Long-held positions exceed one funding-history page (binance caps each page at ~100)."""
        from bot.domain.value_objects.money import Money

        _page_limit = 2
        t0 = int(ANCHOR.timestamp() * 1000)
        e1 = {"timestamp": t0 + 3_600_000, "amount": "0.5", "id": "f1"}
        e2 = {"timestamp": t0 + 7_200_000, "amount": "0.5", "id": "f2"}
        e3 = {"timestamp": t0 + 10_800_000, "amount": "0.5", "id": "f3"}

        async def _pages(_symbol, since, limit):
            assert limit == 2
            if since == t0:
                return [e1, e2]  # full page -> continue
            if since == e2["timestamp"]:
                return [e2, e3]  # e2 dup (deduped) + e3 new, full -> continue
            return []  # empty -> stop

        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(side_effect=_pages)
        gw = _make_gateway(client)
        monkeypatch.setattr(type(gw._profile), "funding_history_page_limit", lambda _self: _page_limit)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money(Decimal("1.5"))  # e1+e2+e3, e2 counted once
        assert client.fetch_funding_history.await_count == 3

    @pytest.mark.asyncio
    async def test_paginates_when_venue_clamps_page_below_requested_limit(self, monkeypatch) -> None:
        """A page SHORTER than the requested limit is not proof of the last page: venues clamp each
        call to their own cap regardless of `limit` (bybit: 50 vs our 1000).
        """
        from bot.domain.value_objects.money import Money

        _page_limit = 10
        t0 = int(ANCHOR.timestamp() * 1000)
        ev = [{"timestamp": t0 + (i + 1) * 3_600_000, "amount": "0.5", "id": f"f{i}"} for i in range(5)]

        async def _pages(_symbol, since, limit):
            assert limit == 10  # requested - but the venue ignores it below
            if since == t0:
                return ev[0:3]  # venue-clamped to 3 (< limit) - not last
            if since == ev[2]["timestamp"]:
                return ev[2:5]  # boundary dup + 2 new
            return [ev[4]]  # all dup -> no progress -> stop

        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(side_effect=_pages)
        gw = _make_gateway(client)
        monkeypatch.setattr(type(gw._profile), "funding_history_page_limit", lambda _self: _page_limit)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money(Decimal("2.5"))  # all 5 events, dups once
        assert client.fetch_funding_history.await_count == 3

    @pytest.mark.asyncio
    async def test_skips_non_dict_and_missing_timestamp_events(self) -> None:
        """Junk page entries are handled: non-dict skipped; events before the anchor dropped; a
        timestamp-less event is still summed (don't drop real funding because the venue omitted a
        ts).
        """
        from bot.domain.value_objects.money import Money

        order_ts_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(
            return_value=[
                "not-a-dict",  # skipped
                {"timestamp": order_ts_ms - 1, "amount": "9"},  # before anchor -> dropped
                {"timestamp": None, "amount": "0.1", "id": "a"},  # no ts -> still summed
                {"timestamp": order_ts_ms + 60_000, "amount": "0.4"},  # normal
            ],
        )
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money(Decimal("0.5"))  # 0.1 (no-ts) + 0.4 (normal)

    @pytest.mark.asyncio
    async def test_empty_funding_history_returns_zero(self) -> None:
        """No funding events since the anchor (first page empty) -> zero."""
        from bot.domain.value_objects.money import Money

        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(return_value=[])
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money.zero()

    @pytest.mark.asyncio
    async def test_funding_history_attribute_error_returns_zero(self) -> None:
        """Client without fetch_funding_history (AttributeError) -> zero, no crash."""
        from bot.domain.value_objects.money import Money

        client = AsyncMock()
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(exchange_order_id="ord-1"))
        client.fetch_funding_history = AsyncMock(side_effect=AttributeError("no method"))
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
        )
        assert result == Money.zero()

    @pytest.mark.asyncio
    async def test_position_opened_at_is_primary_lower_bound(self) -> None:
        from bot.domain.value_objects.money import Money

        opened_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock()
        client.fetch_funding_history = AsyncMock(
            return_value=[
                {"timestamp": opened_ms + 3_600_000, "amount": "0.5"},
                {"timestamp": opened_ms + 7_200_000, "amount": "0.7"},
            ],
        )
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-1",
            position_opened_at=ANCHOR,
        )

        assert result == Money(Decimal("1.2"))
        client.fetch_order.assert_not_awaited()
        # First page anchored at opened_at; second call is the trailing
        # confirmation page (all-dup -> stop), not double-counting.
        assert client.fetch_funding_history.await_args_list[0].args == ("BTC/USDT:USDT",)
        assert client.fetch_funding_history.await_args_list[0].kwargs == {"since": opened_ms, "limit": 100}
        assert client.fetch_funding_history.await_count == 2

    @pytest.mark.asyncio
    async def test_opened_at_survives_aged_order(self) -> None:
        """The exact live failure: the placement order has aged out of the venue's lookup window
        (fetch_order would raise OrderNotFound), but `position_opened_at` is present so funding is
        still computed.
        """
        import ccxt

        from bot.domain.value_objects.money import Money

        opened_ms = int(ANCHOR.timestamp() * 1000)
        client = AsyncMock()
        client.fetch_order = AsyncMock(side_effect=ccxt.OrderNotFound("aged out of last 500"))
        client.fetch_funding_history = AsyncMock(
            return_value=[{"timestamp": opened_ms + 3_600_000, "amount": "-18.47"}],
        )
        gw = _make_gateway(client, exchange=Exchange("bybit"))

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ord-aged",
            position_opened_at=ANCHOR,
        )

        # bybit sign-flip: a -18.47 execFee is a +18.47 credit in our ledger.
        assert result == Money(Decimal("18.47"))
        client.fetch_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_opened_at_and_no_order_id_returns_zero(self) -> None:
        """Legacy row with neither anchor: nothing to count from -> zero, no API calls."""
        from bot.domain.value_objects.money import Money

        client = AsyncMock()
        client.fetch_order = AsyncMock()
        client.fetch_funding_history = AsyncMock()
        gw = _make_gateway(client)

        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="",
            position_opened_at=None,
        )
        assert result == Money.zero()
        client.fetch_order.assert_not_awaited()
        client.fetch_funding_history.assert_not_awaited()


# lifecycle


class TestClose:
    @pytest.mark.asyncio
    async def test_close_calls_client_close(self) -> None:
        client = AsyncMock()
        client.close = AsyncMock()
        gw = _make_gateway(client)

        await gw.close()
        client.close.assert_awaited_once()


class TestPlaceOrderPostOnly:
    """post_only=True on LIMIT orders triggers per-venue param injection (Binance: timeInForce=GTX;
    OKX: postOnly=True) via Profile.
    """

    @pytest.mark.asyncio
    async def test_binance_limit_post_only_sets_gtx_tif(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        gw = _make_gateway(client)  # default exchange = binance via _make_gateway

        await gw.place_order(_req(order_type=OrderType.LIMIT, limit_price="60000", post_only=True))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"].get("timeInForce") == "GTX"
        # Should not also set postOnly param (Binance path uses TIF only).
        assert "postOnly" not in kwargs["params"]

    @pytest.mark.asyncio
    async def test_okx_limit_post_only_sets_post_only_param(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        gw = _make_gateway(client, exchange=Exchange("okx"))

        await gw.place_order(_req(order_type=OrderType.LIMIT, limit_price="60000", post_only=True))

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["params"].get("postOnly") is True
        # OKX must not use GTX (its TIF enum doesn't include it).
        assert kwargs["params"].get("timeInForce") != "GTX"

    @pytest.mark.asyncio
    async def test_no_post_only_does_not_inject(self) -> None:
        # Existing market-only callers must not see any post-only fields.
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_req())  # MARKET; post_only=False default

        kwargs = client.create_order.await_args.kwargs
        assert "timeInForce" not in kwargs["params"]
        assert "postOnly" not in kwargs["params"]


class TestPlaceOrderLimitPricePrecision:
    """LIMIT prices must be rounded to the symbol's tickSize via `client.price_to_precision` before
    being submitted.
    """

    @pytest.mark.asyncio
    async def test_limit_price_rounded_via_price_to_precision(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        gw = _make_gateway(client)

        client.price_to_precision = MagicMock(side_effect=lambda _s, p: f"{p:.2f}")

        await gw.place_order(_req(order_type=OrderType.LIMIT, limit_price="3500.123456"))

        kwargs = client.create_order.await_args.kwargs
        # Submitted price reflects the rounded value, not the raw one.
        assert kwargs["price"] == pytest.approx(3500.12)
        # The rounding helper was consulted for this order.
        client.price_to_precision.assert_called_once()
        called_symbol, called_price = client.price_to_precision.call_args.args
        # Profile maps BTCUSDT -> BTC/USDT:USDT for the binance fixture.
        assert called_symbol == "BTC/USDT:USDT"
        assert called_price == pytest.approx(3500.123456)

    @pytest.mark.asyncio
    async def test_market_orders_skip_price_precision(self) -> None:
        # MARKET requests carry no limit_price and must not invoke the helper.
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)
        client.price_to_precision = MagicMock(side_effect=AssertionError("should not be called"))

        await gw.place_order(_req())  # MARKET

        client.price_to_precision.assert_not_called()


class TestPlaceOrderRejectReason:
    """Post-only-cross rejections map to OrderRejectReason.WOULD_CROSS."""

    @pytest.mark.asyncio
    async def test_would_cross_rejection_sets_reject_reason(self) -> None:
        import ccxt

        client = AsyncMock()
        # Binance's actual error shape on post-only-cross.
        client.create_order = AsyncMock(side_effect=ccxt.InvalidOrder("-2010 Order would immediately match and take"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.LIMIT, limit_price="60000", post_only=True))

        assert result.status is OrderStatus.REJECTED
        from bot.application.dto.order import OrderRejectReason

        assert result.reject_reason is OrderRejectReason.WOULD_CROSS

    @pytest.mark.asyncio
    async def test_unrelated_rejection_has_no_reject_reason(self) -> None:
        import ccxt

        client = AsyncMock()
        client.create_order = AsyncMock(side_effect=ccxt.InsufficientFunds("balance low"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req())

        assert result.status is OrderStatus.REJECTED
        assert result.reject_reason is None


# Position-delta fill resolution (phemex-class venues)


def _phemex_req(
    *,
    side: Side = Side.LONG,
    quantity: str = "40",
    reduce_only: bool = False,
) -> OrderRequest:
    return OrderRequest(
        symbol=Symbol("DOGEUSDT"),
        exchange=Exchange("phemex"),
        side=side,
        quantity=Quantity(Decimal(quantity)),
        order_type=OrderType.MARKET,
        client_order_id="cli-ph-1",
        reduce_only=reduce_only,
    )


def _pos(side: str, contracts: float, entry: float) -> dict[str, Any]:
    return {"side": side, "contracts": contracts, "entryPrice": entry}


@pytest.fixture
def fast_phemex_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    from bot.infrastructure.exchanges.profile import PositionFillResolution
    from bot.infrastructure.exchanges.profiles.phemex import PhemexProfile

    monkeypatch.setattr(
        PhemexProfile,
        "position_fill_resolution",
        lambda self: PositionFillResolution(confirm_budget_sec=0.2, price_budget_sec=0.15, poll_interval_sec=0.01),
    )


class TestPositionDeltaFillResolution:
    """Phemex api-data lag (30-70s) makes fetch_order/fetch_my_trades blind to fresh fills; the
    position book (~2-3s) is the source of truth.
    """

    @pytest.mark.asyncio
    async def test_open_from_flat_resolves_via_position(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        # Warehouse blind: fetch_order keeps returning the unfilled struct.
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(side_effect=chain([[]], repeat([_pos("long", 40.0, 0.07267)])))
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(_phemex_req())

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is not None
        assert result.fill_price.value == Decimal("0.07267")
        assert result.filled_quantity.value == Decimal("40")

    @pytest.mark.asyncio
    async def test_open_onto_existing_position_uses_avg_blend(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        # pre: long 60 @ 0.070; post: long 100 @ 0.0712 fill = (0.0712*100 -
        # 0.070*60) / 40 = 0.073
        client.fetch_positions = AsyncMock(
            side_effect=chain([[_pos("long", 60.0, 0.070)]], repeat([_pos("long", 100.0, 0.0712)]))
        )
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(_phemex_req())

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is not None
        assert result.fill_price.value == Decimal("0.073")

    @pytest.mark.asyncio
    async def test_close_confirms_flat_then_chases_warehouse_price(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        calls = {"n": 0}

        def _order_lookup(*a: Any, **kw: Any) -> dict[str, Any]:
            # Warehouse blind for the first lookups, then surfaces the fill.
            calls["n"] += 1
            if calls["n"] < 4:
                return _fake_ccxt_open_order()
            return _fake_ccxt_order(filled=40.0, amount=40.0, fill_price=0.07242)

        client.fetch_order = AsyncMock(side_effect=_order_lookup)
        client.fetch_positions = AsyncMock(side_effect=chain([[_pos("long", 40.0, 0.07267)]], repeat([])))
        gw = _make_gateway(
            client, exchange=Exchange("phemex"), fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.01
        )

        result = await gw.place_order(_phemex_req(side=Side.SHORT, reduce_only=True))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is not None
        assert result.fill_price.value == Decimal("0.07242")

    @pytest.mark.asyncio
    async def test_close_price_timeout_returns_unresolved(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(side_effect=chain([[_pos("long", 40.0, 0.07267)]], repeat([])))
        gw = _make_gateway(
            client, exchange=Exchange("phemex"), fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.01
        )

        result = await gw.place_order(_phemex_req(side=Side.SHORT, reduce_only=True))

        # Fill was CONFIRMED via the position book, but without a price we must
        # not report FILLED (RIF crash class) - the close-retry path finalizes
        # later when the warehouse catches up.
        assert result.status is OrderStatus.OPEN
        assert result.fill_price is None

    @pytest.mark.asyncio
    async def test_confirm_timeout_leaves_snapshot_unchanged(self, fast_phemex_budgets: None) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(return_value=[])  # delta never appears
        gw = _make_gateway(
            client, exchange=Exchange("phemex"), fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.01
        )

        result = await gw.place_order(_phemex_req())

        assert result.status is OrderStatus.OPEN
        assert result.filled_quantity.value == Decimal(0)

    @pytest.mark.asyncio
    async def test_unflagged_venue_never_touches_positions(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        client.fetch_positions = AsyncMock()
        gw = _make_gateway(client)  # binance

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.FILLED
        client.fetch_positions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_close_price_resolves_via_closed_orders_index(self, fast_phemex_budgets: None) -> None:
        """The closed-orders list is a separate warehouse index that surfaces fills earlier than
        by-order-id (measured ~55s vs 70s+ on phemex) - the price chase must consult it too.
        """
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order(exchange_order_id="ph-ex-9"))
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order(exchange_order_id="ph-ex-9"))
        client.fetch_closed_orders = AsyncMock(
            return_value=[_fake_ccxt_order(exchange_order_id="ph-ex-9", filled=40.0, amount=40.0, fill_price=0.07239)]
        )
        client.fetch_positions = AsyncMock(side_effect=chain([[_pos("long", 40.0, 0.07267)]], repeat([])))
        gw = _make_gateway(
            client, exchange=Exchange("phemex"), fill_poll_timeout_sec=0.02, fill_poll_interval_sec=0.01
        )

        result = await gw.place_order(_phemex_req(side=Side.SHORT, reduce_only=True))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is not None
        assert result.fill_price.value == Decimal("0.07239")


class TestPollTreatsFreshNotFoundAsTransient:
    """kucoin migrates instant-filled MARKET orders active->done with a ~1-2s gap during which
    fetch_order 404s.
    """

    @pytest.mark.asyncio
    async def test_not_found_then_filled_resolves(self) -> None:
        from itertools import chain, repeat

        import ccxt as ccxt_sync

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(
            side_effect=chain(
                [ccxt_sync.OrderNotFound("gone"), ccxt_sync.OrderNotFound("gone")],
                repeat(_fake_ccxt_order()),
            )
        )
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.FILLED
        assert result.fill_price is not None

    @pytest.mark.asyncio
    async def test_persistent_not_found_still_terminal_at_deadline(self) -> None:
        import ccxt as ccxt_sync

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(side_effect=ccxt_sync.OrderNotFound("gone"))
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.MARKET))

        assert result.status is OrderStatus.NOT_FOUND


class TestSetLeverageGateCrossEncoding:
    @pytest.mark.asyncio
    async def test_cross_zero_resolves_via_cross_leverage_limit(self) -> None:
        client = AsyncMock()
        client.set_margin_mode = AsyncMock()
        client.set_leverage = AsyncMock(return_value={"leverage": "0", "cross_leverage_limit": "3", "mode": "single"})
        gw = _make_gateway(client, exchange=Exchange("gate"))

        result = await gw.set_leverage(symbol=Symbol("DOGEUSDT"), leverage=3, margin_mode="cross")

        assert result.accepted == 3
        assert result.ok
        client.set_margin_mode.assert_not_awaited()  # profile skips the call

    @pytest.mark.asyncio
    async def test_genuine_zero_without_cross_limit_stays_zero(self) -> None:
        client = AsyncMock()
        client.set_leverage = AsyncMock(return_value={"leverage": "0"})
        gw = _make_gateway(client, exchange=Exchange("gate"))

        result = await gw.set_leverage(symbol=Symbol("DOGEUSDT"), leverage=3, margin_mode="cross")

        assert result.accepted == 0
        assert not result.ok


class TestFundingHistoryPageLimit:
    """The page size is a venue fact, and a generous one is dangerous."""

    def test_the_default_stays_within_what_every_venue_accepts(self) -> None:
        from bot.infrastructure.exchanges.profiles import try_profile_for

        for venue in ("okx", "binance", "bybit", "bitget", "mexc", "gate"):
            limit = try_profile_for(Exchange(venue)).funding_history_page_limit()
            assert 0 < limit <= 100, f"{venue} would risk okx-style silent truncation"

    @pytest.mark.asyncio
    async def test_the_gateway_asks_for_what_the_profile_says(self) -> None:
        client = AsyncMock()
        client.fetch_funding_history = AsyncMock(return_value=[])
        gw = _make_gateway(client)

        await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"), since_exchange_order_id=None, position_opened_at=ANCHOR
        )

        assert client.fetch_funding_history.await_args.kwargs["limit"] == (gw._profile.funding_history_page_limit())

    @pytest.mark.asyncio
    async def test_a_full_page_that_skips_the_anchor_is_reported(self, monkeypatch) -> None:
        # The okx signature: a page as large as we asked for whose oldest row
        # is well after `since`, meaning there is an unreachable tail.
        t0 = int(ANCHOR.timestamp() * 1000)
        rows = [{"timestamp": t0 + 10_000_000 + i, "amount": "1", "id": f"f{i}"} for i in range(3)]

        async def _pages(_symbol, since, limit):
            return rows if since == t0 else []

        client = AsyncMock()
        client.fetch_funding_history = AsyncMock(side_effect=_pages)
        gw = _make_gateway(client)
        monkeypatch.setattr(type(gw._profile), "funding_history_page_limit", lambda _self: 3)

        import structlog

        with structlog.testing.capture_logs() as logs:
            await gw.get_funding_payment_since(
                symbol=Symbol("BTCUSDT"), since_exchange_order_id=None, position_opened_at=ANCHOR
            )

        assert any(entry.get("event") == "funding_history_possibly_truncated" for entry in logs)


class TestMarketOrderOnAPricedVenue:
    """Venues without a native MARKET type (lighter) demand a price."""

    @staticmethod
    def _priced_gateway(client: AsyncMock, *, bid: float = 100.0, ask: float = 101.0):
        client.fetch_ticker = AsyncMock(return_value={"bid": bid, "ask": ask})
        client.price_to_precision = lambda symbol, price: f"{price:.4f}"
        return _make_gateway(client)

    @pytest.mark.asyncio
    async def test_a_buy_crosses_the_ask(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value={"id": "1", "status": "closed", "average": 105, "filled": 1})
        gw = self._priced_gateway(client)
        monkeypatch.setattr(type(gw._profile), "market_order_requires_price", lambda self: True, raising=False)

        await gw.place_order(_req(side=Side.LONG))

        # ask 101 crossed by the 5% default bound
        assert client.create_order.await_args.kwargs["price"] == pytest.approx(106.05)

    @pytest.mark.asyncio
    async def test_a_sell_crosses_the_bid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value={"id": "1", "status": "closed", "average": 95, "filled": 1})
        gw = self._priced_gateway(client)
        monkeypatch.setattr(type(gw._profile), "market_order_requires_price", lambda self: True, raising=False)

        await gw.place_order(_req(side=Side.SHORT))

        assert client.create_order.await_args.kwargs["price"] == pytest.approx(95.0)

    @pytest.mark.asyncio
    async def test_an_unquotable_venue_does_not_get_a_priceless_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pricing off nothing is how a fill lands anywhere; refuse instead."""
        client = AsyncMock()
        client.create_order = AsyncMock()
        gw = self._priced_gateway(client, bid=0.0, ask=0.0)
        client.fetch_ticker = AsyncMock(return_value={"bid": 0, "ask": 0, "last": 0})
        monkeypatch.setattr(type(gw._profile), "market_order_requires_price", lambda self: True, raising=False)

        with pytest.raises(ValueError, match="no quote"):
            await gw.place_order(_req(side=Side.LONG))
        client.create_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_normal_venue_still_sends_no_price(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value={"id": "1", "status": "closed", "average": 100, "filled": 1})
        gw = _make_gateway(client)

        await gw.place_order(_req(side=Side.LONG))

        assert client.create_order.await_args.kwargs["price"] is None


class TestCrossingPriceSource:
    """Where the crossing price comes from is a venue fact too."""

    @pytest.mark.asyncio
    async def test_a_bookless_ticker_venue_is_priced_from_the_book(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value={"id": "1", "status": "closed", "average": 1, "filled": 1})
        client.fetch_order_book = AsyncMock(return_value={"bids": [[0.66641, 500]], "asks": [[0.66716, 448]]})
        client.fetch_ticker = AsyncMock(side_effect=AssertionError("must not ask a ticker without a BBO"))
        client.price_to_precision = lambda symbol, price: f"{price:.5f}"
        gw = _make_gateway(client, exchange=Exchange("lighter"))
        monkeypatch.setattr(type(gw._profile), "market_order_requires_price", lambda self: True, raising=False)

        await gw.place_order(_req(side=Side.LONG))

        assert client.create_order.await_args.kwargs["price"] == pytest.approx(0.66716 * 1.05, rel=1e-4)

    @pytest.mark.asyncio
    async def test_an_empty_book_refuses_rather_than_guesses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock()
        client.fetch_order_book = AsyncMock(return_value={"bids": [], "asks": []})
        client.price_to_precision = lambda symbol, price: f"{price:.5f}"
        gw = _make_gateway(client, exchange=Exchange("lighter"))
        monkeypatch.setattr(type(gw._profile), "market_order_requires_price", lambda self: True, raising=False)

        with pytest.raises(ValueError, match="no quote"):
            await gw.place_order(_req(side=Side.LONG))
        client.create_order.assert_not_awaited()


class TestFetchBalanceAsksTheProfile:
    """The profile decides where this venue keeps its equity and maintenance margin; the gateway hands
    the raw answer over and uses whatever comes back.
    """

    @pytest.mark.asyncio
    async def test_profile_equity_and_maintenance_reach_the_dto(self) -> None:
        client = AsyncMock()
        raw = {"total": {"USDT": 1000}, "used": {"USDT": 300}, "free": {"USDT": 700}, "info": {"x": 1}}
        client.fetch_balance = AsyncMock(return_value=raw)
        gw = _make_gateway(client)
        gw._profile = MagicMock(
            account_equity=MagicMock(return_value=Decimal("940")),
            maintenance_margin=MagicMock(return_value=Decimal("3")),
        )

        bal = await gw.fetch_balance()

        assert bal.total_equity.amount == Decimal("940")
        assert bal.maintenance_margin is not None
        assert bal.maintenance_margin.amount == Decimal("3")
        gw._profile.account_equity.assert_called_once_with(raw, settlement_currency="USDT")
        gw._profile.maintenance_margin.assert_called_once_with(raw, settlement_currency="USDT")


# Price-capped IOC entry legs


def _ioc_req(*, side: Side = Side.LONG, quantity: str = "0.1", limit_price: str = "60000") -> OrderRequest:
    from bot.application.dto.order import OrderTimeInForce

    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("binance"),
        side=side,
        quantity=Quantity(Decimal(quantity)),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal(limit_price)),
        client_order_id="cli-ioc",
        time_in_force=OrderTimeInForce.IOC,
    )


class TestImmediateLimitOrders:
    """A LIMIT IOC is final within the same window as a MARKET: it gets the venue's TIF spelling, the
    same fill-chase, and a place-time reading of the terminal state (cancelled-with-fills is a
    partial).
    """

    @pytest.mark.asyncio
    async def test_ioc_sets_the_unified_time_in_force(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        await gw.place_order(_ioc_req())

        kwargs = client.create_order.await_args.kwargs
        assert kwargs["type"] == "limit"
        assert kwargs["price"] == 60000.0
        assert kwargs["params"]["timeInForce"] == "IOC"

    @pytest.mark.asyncio
    async def test_phemex_spells_ioc_its_own_way(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        await gw.place_order(_ioc_req())

        assert client.create_order.await_args.kwargs["params"]["timeInForce"] == "ImmediateOrCancel"

    @pytest.mark.asyncio
    async def test_gtc_limit_carries_no_time_in_force(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        gw = _make_gateway(client)

        await gw.place_order(_req(order_type=OrderType.LIMIT))

        assert "timeInForce" not in client.create_order.await_args.kwargs["params"]

    @pytest.mark.asyncio
    async def test_ioc_is_chased_like_a_market_order(self) -> None:
        """binance answers NEW to an IOC and settles a moment later."""
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order())
        gw = _make_gateway(client)

        result = await gw.place_order(_ioc_req())

        assert result.status is OrderStatus.FILLED
        client.fetch_order.assert_awaited()

    @pytest.mark.asyncio
    async def test_expired_unfilled_is_cancelled(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_order(status="expired", filled=0.0, fill_price=0.0))
        gw = _make_gateway(client)

        result = await gw.place_order(_ioc_req())

        assert result.status is OrderStatus.CANCELLED
        assert result.filled_quantity.value == 0
        assert result.fill_price is None

    @pytest.mark.asyncio
    async def test_expired_with_fills_is_a_terminal_partial(self) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(
            return_value=_fake_ccxt_order(status="expired", filled=0.04, fill_price=59990.0)
        )
        gw = _make_gateway(client)

        result = await gw.place_order(_ioc_req())

        assert result.status is OrderStatus.PARTIALLY_FILLED
        assert result.filled_quantity.value == Decimal("0.04")
        assert result.fill_price == Price(Decimal("59990"))

    @pytest.mark.asyncio
    async def test_resting_gtc_cancelled_with_fills_stays_cancelled(self) -> None:
        """The place-time reading is for immediate orders only; a resting limit's snapshot keeps the
        fetch-time vocabulary.
        """
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_order(status="canceled", filled=0.04))
        gw = _make_gateway(client)

        result = await gw.place_order(_req(order_type=OrderType.LIMIT))

        assert result.status is OrderStatus.CANCELLED


class TestImmediateLimitPositionDelta:
    """Scan-venues (phemex-class, lighter) prove fills through the position book."""

    @staticmethod
    def _phemex_ioc(*, side: Side = Side.LONG, quantity: str = "40") -> OrderRequest:
        from bot.application.dto.order import OrderTimeInForce

        return OrderRequest(
            symbol=Symbol("DOGEUSDT"),
            exchange=Exchange("phemex"),
            side=side,
            quantity=Quantity(Decimal(quantity)),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("0.0730")),
            client_order_id="cli-ph-ioc",
            time_in_force=OrderTimeInForce.IOC,
        )

    @pytest.mark.asyncio
    async def test_full_delta_resolves_as_filled(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(side_effect=chain([[]], repeat([_pos("long", 40.0, 0.07267)])))
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(self._phemex_ioc())

        assert result.status is OrderStatus.FILLED
        assert result.filled_quantity.value == Decimal("40")

    @pytest.mark.asyncio
    async def test_partial_delta_resolves_as_partial_with_blended_price(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        # pre: long 60 @ 0.070; post: long 85 @ 0.0709 -> 25 filled fill =
        # (0.0709*85 - 0.070*60) / 25 = 0.07306
        client.fetch_positions = AsyncMock(
            side_effect=chain([[_pos("long", 60.0, 0.070)]], repeat([_pos("long", 85.0, 0.0709)]))
        )
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(self._phemex_ioc())

        assert result.status is OrderStatus.PARTIALLY_FILLED
        assert result.filled_quantity.value == Decimal("25")
        assert result.fill_price is not None
        assert result.fill_price.value == Decimal("0.07306")

    @pytest.mark.asyncio
    async def test_no_delta_is_still_a_confirm_timeout(self, fast_phemex_budgets: None) -> None:
        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(return_value=[])
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(self._phemex_ioc())

        assert result.status is OrderStatus.OPEN
        assert result.filled_quantity.value == 0

    @pytest.mark.asyncio
    async def test_market_partial_delta_stays_a_timeout(self, fast_phemex_budgets: None) -> None:
        from itertools import chain, repeat

        client = AsyncMock()
        client.create_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_order = AsyncMock(return_value=_fake_ccxt_open_order())
        client.fetch_positions = AsyncMock(side_effect=chain([[]], repeat([_pos("long", 25.0, 0.0730)])))
        gw = _make_gateway(client, exchange=Exchange("phemex"))

        result = await gw.place_order(_phemex_req())

        assert result.status is OrderStatus.OPEN
