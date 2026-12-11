"""Tests for AsterV3Gateway - verifies composition of api + translation plus gateway-specific logic."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.aster_v3.aster_translation import (
    ASTER_EXCHANGE,
)
from bot.infrastructure.exchanges.aster_v3.client import AsterAPIError
from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway


def _make_gateway(
    *,
    fill_poll_timeout_sec: float = 0.1,
    fill_poll_interval_sec: float = 0.001,
) -> tuple[AsterV3Gateway, AsyncMock]:
    """Gateway with fast polling defaults for tests."""
    api = AsyncMock()
    api._c = AsyncMock()
    api._c.close = AsyncMock()
    gw = AsterV3Gateway(
        api,
        fill_poll_timeout_sec=fill_poll_timeout_sec,
        fill_poll_interval_sec=fill_poll_interval_sec,
    )
    return gw, api


def _buy_btc_request(
    client_id: str | None = None,
    order_type: OrderType = OrderType.LIMIT,
) -> OrderRequest:
    """LIMIT BUY 0.001 BTCUSDT @ 50000 (or MARKET if order_type=MARKET)."""
    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=ASTER_EXCHANGE,
        side=Side.LONG,
        quantity=Quantity(Decimal("0.001")),
        order_type=order_type,
        limit_price=Price(Decimal("50000")) if order_type is OrderType.LIMIT else None,
        client_order_id=client_id,
    )


def _market_buy_request(client_id: str | None = "mkt-1") -> OrderRequest:
    return _buy_btc_request(client_id=client_id, order_type=OrderType.MARKET)


def _filled_aster_response(**overrides: object) -> dict:
    """Canned Aster response representing a fully-filled order."""
    base = {
        "orderId": 1073446796,
        "clientOrderId": "mkt-1",
        "symbol": "BTCUSDT",
        "status": "FILLED",
        "origQty": "0.001",
        "executedQty": "0.001",
        "avgPrice": "50000",
        "updateTime": 1776944455000,
    }
    base.update(overrides)
    return base


def _new_aster_response(**overrides: object) -> dict:
    """Canned Aster response representing an accepted-but-not-yet-filled order."""
    base = {
        "orderId": 1073446796,
        "clientOrderId": "mkt-1",
        "symbol": "BTCUSDT",
        "status": "NEW",
        "origQty": "0.001",
        "executedQty": "0",
        "avgPrice": "0",
        "updateTime": 1776944455000,
    }
    base.update(overrides)
    return base


class TestProperties:
    def test_exchange_is_aster(self) -> None:
        gw, _ = _make_gateway()
        assert gw.exchange == Exchange("aster")

    @pytest.mark.asyncio
    async def test_close_delegates_to_client(self) -> None:
        gw, api = _make_gateway()
        await gw.close()
        api._c.close.assert_awaited_once()


class TestPlaceOrderLimit:
    """LIMIT orders - no polling, no newOrderRespType injection."""

    @pytest.mark.asyncio
    async def test_success_returns_order_result(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        request = _buy_btc_request()
        result = await gw.place_order(request)
        assert isinstance(result, OrderResult)
        assert result.request is request
        assert result.exchange_order_id == "1073446796"
        assert result.status == OrderStatus.OPEN
        assert result.filled_quantity == Quantity(Decimal(0))
        assert result.fees_paid == Money.zero()

    @pytest.mark.asyncio
    async def test_translates_request_to_aster_params(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        await gw.place_order(_buy_btc_request())
        call = api.new_order.call_args
        assert call.kwargs["symbol"] == "BTCUSDT"
        assert call.kwargs["side"] == "BUY"
        assert call.kwargs["order_type"] == "LIMIT"
        assert call.kwargs["quantity"] == "0.001"
        assert call.kwargs["price"] == "50000"
        assert call.kwargs["time_in_force"] == "GTC"

    @pytest.mark.asyncio
    async def test_limit_order_does_not_set_new_order_resp_type(self) -> None:
        """LIMIT orders shouldn't need RESULT - the caller doesn't expect sync fill."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        await gw.place_order(_buy_btc_request())
        call = api.new_order.call_args
        assert "new_order_resp_type" not in call.kwargs

    @pytest.mark.asyncio
    async def test_passes_client_order_id_when_set(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        await gw.place_order(_buy_btc_request(client_id="my-id-42"))
        call = api.new_order.call_args
        assert call.kwargs["client_order_id"] == "my-id-42"

    @pytest.mark.asyncio
    async def test_insufficient_margin_returns_rejected_result(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-2019, "Margin is insufficient"))
        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED
        assert result.exchange_order_id is None
        assert result.filled_quantity == Quantity(Decimal(0))

    @pytest.mark.asyncio
    async def test_invalid_symbol_returns_rejected_result(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-1121, "Invalid symbol."))
        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED

    @pytest.mark.asyncio
    async def test_unknown_error_code_still_rejected(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-9999, "Some new error"))
        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED

    @pytest.mark.asyncio
    async def test_post_only_cross_rejection_sets_reject_reason(self) -> None:
        """Aster -2010 ('Order would immediately match and take') on a post-only LIMIT classifies as
        WOULD_CROSS so the maker executor can trigger an immediate taker fallback.
        """
        from bot.application.dto.order import OrderRejectReason

        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-2010, "Order would immediately match and take"))
        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED
        assert result.reject_reason is OrderRejectReason.WOULD_CROSS

    @pytest.mark.asyncio
    async def test_unrelated_rejection_has_no_reject_reason(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-2019, "Margin is insufficient"))
        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED
        assert result.reject_reason is None


class TestLimitPricePrecision:
    """LIMIT prices must round to the symbol's tickSize."""

    def _filters_for(self, tick: str = "0.01") -> object:
        from bot.domain.value_objects.symbol import Symbol
        from bot.domain.value_objects.symbol_filters import SymbolFilters
        from bot.infrastructure.market_data.in_memory_symbol_filters import (
            InMemorySymbolFiltersProvider,
        )

        provider = InMemorySymbolFiltersProvider()
        provider.register(
            ASTER_EXCHANGE,
            Symbol("BTCUSDT"),
            SymbolFilters(price_tick=Decimal(tick)),
        )
        return provider

    def _gw_with_filters(self, provider: object) -> tuple[AsterV3Gateway, AsyncMock]:
        api = AsyncMock()
        api._c = AsyncMock()
        api._c.close = AsyncMock()
        gw = AsterV3Gateway(
            api,
            fill_poll_timeout_sec=0.1,
            fill_poll_interval_sec=0.001,
            symbol_filters=provider,  # type: ignore[arg-type]
        )
        return gw, api

    @pytest.mark.asyncio
    async def test_long_limit_rounds_down(self) -> None:
        provider = self._filters_for(tick="0.01")
        gw, api = self._gw_with_filters(provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12789")),
        )

        await gw.place_order(request)

        # Submitted price reflects rounded-down value (50000.12, not 50000.13).
        kwargs = api.new_order.await_args.kwargs
        assert kwargs["price"] == "50000.12"

    @pytest.mark.asyncio
    async def test_short_limit_rounds_up(self) -> None:
        provider = self._filters_for(tick="0.01")
        gw, api = self._gw_with_filters(provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.SHORT,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12100")),
        )

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        assert kwargs["price"] == "50000.13"

    @pytest.mark.asyncio
    async def test_already_aligned_price_unchanged(self) -> None:
        provider = self._filters_for(tick="0.01")
        gw, api = self._gw_with_filters(provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12")),
        )

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        assert kwargs["price"] == "50000.12"

    @pytest.mark.asyncio
    async def test_market_orders_untouched(self) -> None:
        # MARKET requests have no limit_price; round helper must skip them.
        provider = self._filters_for(tick="0.01")
        gw, api = self._gw_with_filters(provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = _market_buy_request(client_id="m-1")

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        # MARKET responses do not pass a price field through Aster params.
        assert "price" not in kwargs

    @pytest.mark.asyncio
    async def test_missing_filter_passes_through_raw_price(self) -> None:
        # No symbol in registry -> raw price goes out, exchange will reject if
        # precision is wrong (legacy behaviour, fail-loud).
        from bot.infrastructure.market_data.in_memory_symbol_filters import (
            InMemorySymbolFiltersProvider,
        )

        empty_provider = InMemorySymbolFiltersProvider()
        gw, api = self._gw_with_filters(empty_provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12789")),
        )

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        # Untouched - gateway has no filter, can't round.
        assert kwargs["price"] == "50000.12789"

    @pytest.mark.asyncio
    async def test_zero_tick_treated_as_unknown(self) -> None:
        # price_tick=0 in SymbolFilters means "no constraint reported" by the
        # loader.
        from bot.domain.value_objects.symbol_filters import SymbolFilters
        from bot.infrastructure.market_data.in_memory_symbol_filters import (
            InMemorySymbolFiltersProvider,
        )

        provider = InMemorySymbolFiltersProvider()
        provider.register(
            ASTER_EXCHANGE,
            Symbol("BTCUSDT"),
            SymbolFilters(price_tick=Decimal(0)),
        )
        gw, api = self._gw_with_filters(provider)
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12789")),
        )

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        assert kwargs["price"] == "50000.12789"

    @pytest.mark.asyncio
    async def test_no_provider_passes_through_raw_price(self) -> None:
        # Bare gateway (no SymbolFiltersProvider injected) - legacy default,
        # used by some test paths.
        gw, api = _make_gateway()  # uses default symbol_filters=None
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        request = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000.12789")),
        )

        await gw.place_order(request)

        kwargs = api.new_order.await_args.kwargs
        assert kwargs["price"] == "50000.12789"


class TestNotionalLimitCooldown:
    """Aster -5018 cooldown behavior."""

    def setup_method(self) -> None:
        # Tests share class-level state; clear before each.
        AsterV3Gateway._notional_limit_cooldowns.clear()

    @pytest.mark.asyncio
    async def test_5018_registers_cooldown(self) -> None:
        """First -5018 rejection registers the symbol in the cooldown registry."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(
            side_effect=AsterAPIError(
                -5018,
                "You've reached the maximum notional value limit for this symbol.",
            )
        )

        result = await gw.place_order(_buy_btc_request())
        assert result.status == OrderStatus.REJECTED
        assert "BTCUSDT" in AsterV3Gateway._notional_limit_cooldowns

    @pytest.mark.asyncio
    async def test_open_within_cooldown_skips_http_call(self) -> None:
        """Once a symbol is in cooldown, a non-reduce_only place_order returns REJECTED *without*
        invoking new_order.
        """
        gw, api = _make_gateway()
        # Pre-seed the cooldown as if a -5018 had just fired.
        import time

        AsterV3Gateway._notional_limit_cooldowns["BTCUSDT"] = time.monotonic() + 3600.0
        api.new_order = AsyncMock()  # should never be called

        result = await gw.place_order(_buy_btc_request())

        assert result.status == OrderStatus.REJECTED
        api.new_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reduce_only_bypasses_cooldown(self) -> None:
        """Rollbacks and closes use reduce_only=True."""
        gw, api = _make_gateway()
        import time

        AsterV3Gateway._notional_limit_cooldowns["BTCUSDT"] = time.monotonic() + 3600.0
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        # A live long for the reduce_only SELL to reduce - otherwise the
        # reduceOnly guard would (correctly) suppress a send against a flat
        # position.
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0.001"}])

        # Build a reduce_only=True request (the rollback path)
        unwind = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.SHORT,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.MARKET,
            client_order_id="rb-1",
            reduce_only=True,
        )

        result = await gw.place_order(unwind)

        assert result.status == OrderStatus.FILLED
        api.new_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_expired_cooldown_clears_and_retries(self) -> None:
        """After the cooldown window passes, the entry is removed from the registry and a fresh attempt
        goes through to the exchange.
        """
        gw, api = _make_gateway()
        import time

        # Set cooldown to a time in the PAST -- expired.
        AsterV3Gateway._notional_limit_cooldowns["BTCUSDT"] = time.monotonic() - 1.0
        api.new_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.FILLED
        api.new_order.assert_awaited_once()
        # Expired entry should have been cleared by the place_order.
        assert "BTCUSDT" not in AsterV3Gateway._notional_limit_cooldowns

    @pytest.mark.asyncio
    async def test_other_error_codes_do_not_register_cooldown(self) -> None:
        """Only -5018 registers a cooldown; other rejections (insufficient margin, invalid symbol,
        etc.) leave the registry untouched.
        """
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-2019, "Margin is insufficient"))

        result = await gw.place_order(_buy_btc_request())

        assert result.status == OrderStatus.REJECTED
        assert "BTCUSDT" not in AsterV3Gateway._notional_limit_cooldowns


class TestPlaceOrderMarketSyncFill:
    """MARKET orders - the async-fill fix."""

    @pytest.mark.asyncio
    async def test_market_sets_new_order_resp_type_result(self) -> None:
        """Gateway must request synchronous-fill response for MARKET."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        await gw.place_order(_market_buy_request())
        call = api.new_order.call_args
        assert call.kwargs["new_order_resp_type"] == "RESULT"

    @pytest.mark.asyncio
    async def test_market_filled_synchronously_returns_filled_result(self) -> None:
        """Happy path: RESULT gives us FILLED immediately, no polling."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_filled_aster_response())
        api.query_order = AsyncMock()  # Should not be called

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.FILLED
        assert result.filled_quantity == Quantity(Decimal("0.001"))
        assert result.fill_price == Price(Decimal("50000"))
        api.query_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_market_rejected_returns_rejected_no_polling(self) -> None:
        """AsterAPIError still short-circuits - no polling on rejection."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(side_effect=AsterAPIError(-2019, "Margin insufficient"))
        api.query_order = AsyncMock()

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.REJECTED
        api.query_order.assert_not_awaited()


class TestPlaceOrderMarketPolling:
    """MARKET polling scenarios - RESULT didn't give terminal, we poll."""

    @pytest.mark.asyncio
    async def test_new_then_filled_on_first_poll(self) -> None:
        """Initial response is NEW, first query returns FILLED - classic case."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        api.query_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.FILLED
        assert result.filled_quantity == Quantity(Decimal("0.001"))
        assert result.fill_price == Price(Decimal("50000"))
        api.query_order.assert_awaited()
        # Exactly one poll (first attempt landed terminal)
        assert api.query_order.await_count == 1

    @pytest.mark.asyncio
    async def test_polling_prefers_exchange_order_id(self) -> None:
        """query_order should use order_id when we have it - cheaper lookup."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response(orderId=555))
        api.query_order = AsyncMock(return_value=_filled_aster_response())

        await gw.place_order(_market_buy_request(client_id="cli-x"))

        # First poll should use order_id, not client_order_id
        call = api.query_order.call_args
        assert call.kwargs["order_id"] == 555
        assert "client_order_id" not in call.kwargs

    @pytest.mark.asyncio
    async def test_polling_falls_back_to_client_id_when_no_exchange_id(self) -> None:
        """If the initial response didn't include orderId, poll by client id."""
        gw, api = _make_gateway()
        # Response with no orderId - degenerate but possible
        resp = _new_aster_response()
        del resp["orderId"]
        api.new_order = AsyncMock(return_value=resp)
        api.query_order = AsyncMock(return_value=_filled_aster_response())

        await gw.place_order(_market_buy_request(client_id="cli-fallback"))

        call = api.query_order.call_args
        assert call.kwargs["client_order_id"] == "cli-fallback"
        assert "order_id" not in call.kwargs

    @pytest.mark.asyncio
    async def test_polling_returns_last_snapshot_on_timeout(self) -> None:
        """Status stays NEW -> polling times out, returns OPEN."""
        gw, api = _make_gateway(
            fill_poll_timeout_sec=0.02,
            fill_poll_interval_sec=0.005,
        )
        api.new_order = AsyncMock(return_value=_new_aster_response())
        # Every poll returns NEW - never settles
        api.query_order = AsyncMock(return_value=_new_aster_response())

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.OPEN
        # Should have polled multiple times before timeout
        assert api.query_order.await_count >= 2

    @pytest.mark.asyncio
    async def test_polling_exits_on_not_found(self) -> None:
        """Order vanishes mid-poll -> NOT_FOUND is terminal, stop polling."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        # Second call raises -2013 which fetch_order maps to NOT_FOUND
        api.query_order = AsyncMock(side_effect=AsterAPIError(-2013, "Order does not exist."))

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.NOT_FOUND
        assert api.query_order.await_count == 1

    @pytest.mark.asyncio
    async def test_polling_survives_transport_error(self) -> None:
        """Transport error during polling - return last known, don't crash."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response())
        # fetch_order raises a non-AsterAPIError (transport issue)
        api.query_order = AsyncMock(side_effect=ConnectionError("network blip"))

        result = await gw.place_order(_market_buy_request())

        # Should return the initial OPEN snapshot, not propagate the error
        assert result.status == OrderStatus.OPEN
        assert result.exchange_order_id == "1073446796"

    @pytest.mark.asyncio
    async def test_partially_filled_polls_for_completion(self) -> None:
        """PARTIALLY_FILLED is non-terminal too - keep polling."""
        gw, api = _make_gateway()
        api.new_order = AsyncMock(
            return_value=_new_aster_response(
                status="PARTIALLY_FILLED",
                executedQty="0.0005",
                avgPrice="50000",
            )
        )
        # Second poll settles fully
        api.query_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_market_buy_request())

        assert result.status == OrderStatus.FILLED
        assert result.filled_quantity == Quantity(Decimal("0.001"))
        api.query_order.assert_awaited()


class TestCancelOrder:
    @pytest.mark.asyncio
    async def test_success_returns_snapshot(self) -> None:
        gw, api = _make_gateway()
        api.cancel_order = AsyncMock(
            return_value={
                "orderId": 123,
                "clientOrderId": "test-id",
                "symbol": "BTCUSDT",
                "status": "CANCELED",
                "origQty": "0.001",
                "executedQty": "0",
                "avgPrice": "0",
            }
        )
        snapshot = await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            exchange_order_id="123",
        )
        assert snapshot.status == OrderStatus.CANCELLED
        assert snapshot.exchange_order_id == "123"
        assert snapshot.symbol == Symbol("BTCUSDT")

    @pytest.mark.asyncio
    async def test_prefers_exchange_id_over_client_id(self) -> None:
        gw, api = _make_gateway()
        api.cancel_order = AsyncMock(
            return_value={
                "orderId": 555,
                "symbol": "BTCUSDT",
                "status": "CANCELED",
                "origQty": "0.001",
                "executedQty": "0",
                "avgPrice": "0",
            }
        )
        await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-id",
            exchange_order_id="555",
        )
        call = api.cancel_order.call_args
        assert call.kwargs["order_id"] == 555
        assert "client_order_id" not in call.kwargs

    @pytest.mark.asyncio
    async def test_uses_client_id_when_no_exchange_id(self) -> None:
        gw, api = _make_gateway()
        api.cancel_order = AsyncMock(
            return_value={
                "orderId": 555,
                "clientOrderId": "my-id",
                "symbol": "BTCUSDT",
                "status": "CANCELED",
                "origQty": "0.001",
                "executedQty": "0",
                "avgPrice": "0",
            }
        )
        await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-id",
        )
        call = api.cancel_order.call_args
        assert call.kwargs["client_order_id"] == "my-id"
        assert "order_id" not in call.kwargs

    @pytest.mark.asyncio
    async def test_raises_when_no_id_provided(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="client_order_id or exchange"):
            await gw.cancel_order(symbol=Symbol("BTCUSDT"))

    @pytest.mark.asyncio
    async def test_unknown_order_returns_not_found_snapshot(self) -> None:
        gw, api = _make_gateway()
        api.cancel_order = AsyncMock(side_effect=AsterAPIError(-2011, "Unknown order sent."))
        snapshot = await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            exchange_order_id="999",
        )
        assert snapshot.status == OrderStatus.NOT_FOUND
        assert snapshot.exchange_order_id == "999"

    @pytest.mark.asyncio
    async def test_unknown_error_code_propagates(self) -> None:
        gw, api = _make_gateway()
        api.cancel_order = AsyncMock(side_effect=AsterAPIError(-1022, "Signature invalid"))
        with pytest.raises(AsterAPIError) as exc_info:
            await gw.cancel_order(
                symbol=Symbol("BTCUSDT"),
                exchange_order_id="999",
            )
        assert exc_info.value.code == -1022


class TestFetchOrder:
    @pytest.mark.asyncio
    async def test_success_returns_snapshot(self) -> None:
        gw, api = _make_gateway()
        api.query_order = AsyncMock(return_value=_filled_aster_response())
        snapshot = await gw.fetch_order(
            symbol=Symbol("BTCUSDT"),
            exchange_order_id="123",
        )
        assert snapshot.status == OrderStatus.FILLED

    @pytest.mark.asyncio
    async def test_raises_when_no_id_provided(self) -> None:
        gw, _ = _make_gateway()
        with pytest.raises(ValueError, match="client_order_id or exchange"):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"))

    @pytest.mark.asyncio
    async def test_order_does_not_exist_returns_not_found(self) -> None:
        gw, api = _make_gateway()
        api.query_order = AsyncMock(side_effect=AsterAPIError(-2013, "Order does not exist."))
        snapshot = await gw.fetch_order(
            symbol=Symbol("BTCUSDT"),
            exchange_order_id="999",
        )
        assert snapshot.status == OrderStatus.NOT_FOUND
        assert snapshot.exchange_order_id == "999"


class TestFetchPositions:
    @pytest.mark.asyncio
    async def test_filters_flat_positions(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(
            return_value=[
                {
                    "symbol": "BTCUSDT",
                    "positionAmt": "0.010",
                    "entryPrice": "70000",
                    "markPrice": "75000",
                    "unrealizedProfit": "50",
                    "leverage": "20",
                },
                {
                    "symbol": "ETHUSDT",
                    "positionAmt": "0.000",
                    "entryPrice": "0.00",
                    "markPrice": "4000",
                    "unrealizedProfit": "0",
                    "leverage": "10",
                },
                {
                    "symbol": "SOLUSDT",
                    "positionAmt": "-100",
                    "entryPrice": "150",
                    "markPrice": "145",
                    "unrealizedProfit": "500",
                    "leverage": "10",
                },
            ]
        )
        positions = await gw.fetch_positions()
        assert len(positions) == 2
        symbols = {p.symbol.value for p in positions}
        assert symbols == {"BTCUSDT", "SOLUSDT"}

    @pytest.mark.asyncio
    async def test_empty_returns_empty_list(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[])
        assert await gw.fetch_positions() == []


class TestFetchBalance:
    @pytest.mark.asyncio
    async def test_uses_account_endpoint_not_balance(self) -> None:
        gw, api = _make_gateway()
        api.account_info = AsyncMock(
            return_value={
                "totalMarginBalance": "5012.34",
                "totalInitialMargin": "1200.00",
                "availableBalance": "3812.34",
            }
        )
        balance = await gw.fetch_balance()
        api.account_info.assert_awaited_once()
        assert balance.total_equity == Money(Decimal("5012.34"))
        assert balance.used_margin == Money(Decimal("1200.00"))
        assert balance.free_margin == Money(Decimal("3812.34"))


class TestGetQuote:
    @pytest.mark.asyncio
    async def test_returns_market_quote(self) -> None:
        gw, api = _make_gateway()
        api.book_ticker = AsyncMock(
            return_value={
                "symbol": "BTCUSDT",
                "bidPrice": "77419.4",
                "bidQty": "2.5",
                "askPrice": "77419.5",
                "askQty": "1.8",
                "time": 1776944455123,
            }
        )
        quote = await gw.get_quote(Symbol("BTCUSDT"))
        assert quote.symbol == Symbol("BTCUSDT")
        assert quote.bid == Price(Decimal("77419.4"))
        assert quote.ask == Price(Decimal("77419.5"))
        api.book_ticker.assert_awaited_once_with(symbol="BTCUSDT")


class TestFundingPayment:
    @pytest.mark.asyncio
    async def test_two_step_query_sums_income(self) -> None:
        gw, api = _make_gateway()
        api.query_order = AsyncMock(
            return_value={
                "orderId": 42,
                "symbol": "BTCUSDT",
                "status": "FILLED",
                "origQty": "0.01",
                "executedQty": "0.01",
                "avgPrice": "50000",
                "time": 1776000000000,
                "updateTime": 1776000010000,
            }
        )
        api.income_history = AsyncMock(
            return_value=[
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "1.25", "time": 1776100000000},
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "-0.50", "time": 1776200000000},
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "2.75", "time": 1776300000000},
            ]
        )
        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="42",
        )
        assert result == Money(Decimal("3.50"))
        income_call = api.income_history.await_args
        assert income_call.kwargs["symbol"] == "BTCUSDT"
        assert income_call.kwargs["income_type"] == "FUNDING_FEE"
        assert income_call.kwargs["start_time"] == 1776000000000

    @pytest.mark.asyncio
    async def test_missing_reference_order_returns_zero(self) -> None:
        gw, api = _make_gateway()
        api.query_order = AsyncMock(side_effect=AsterAPIError(-2013, "Order does not exist."))
        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="99999",
        )
        assert result == Money.zero()
        api.income_history.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_reference_id_returns_zero_without_query(self) -> None:
        """Empty/whitespace exchange_order_id -> skip API call, return zero."""
        gw, api = _make_gateway()
        api.query_order = AsyncMock()
        api.income_history = AsyncMock()

        for bad_id in ("", "   "):
            result = await gw.get_funding_payment_since(
                symbol=Symbol("BTCUSDT"),
                since_exchange_order_id=bad_id,
            )
            assert result == Money.zero()

        api.query_order.assert_not_awaited()
        api.income_history.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_numeric_reference_id_returns_zero(self) -> None:
        """Malformed id (non-numeric string) -> zero, no crash."""
        gw, api = _make_gateway()
        api.query_order = AsyncMock()
        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="not-a-number",
        )
        assert result == Money.zero()
        api.query_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_position_opened_at_is_primary_bound(self) -> None:
        gw, api = _make_gateway()
        opened = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)
        opened_ms = int(opened.timestamp() * 1000)
        api.query_order = AsyncMock()
        api.income_history = AsyncMock(
            return_value=[
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "1.25", "time": opened_ms + 1},
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "2.75", "time": opened_ms + 2},
            ]
        )
        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="42",
            position_opened_at=opened,
        )
        assert result == Money(Decimal("4.00"))
        api.query_order.assert_not_awaited()
        assert api.income_history.await_args.kwargs["start_time"] == opened_ms

    @pytest.mark.asyncio
    async def test_opened_at_survives_aged_order(self) -> None:
        """Reference order aged out (query_order would raise) but opened_at is present -> funding still
        computed; query_order untouched.
        """
        gw, api = _make_gateway()
        opened = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)
        api.query_order = AsyncMock(side_effect=AsterAPIError(-2013, "Order does not exist."))
        api.income_history = AsyncMock(
            return_value=[{"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "9.0", "time": 1}],
        )
        result = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="aged",
            position_opened_at=opened,
        )
        assert result == Money(Decimal("9.0"))
        api.query_order.assert_not_awaited()


def _reduce_request(
    side: Side,
    qty: str,
    *,
    symbol: str = "BTCUSDT",
    client_id: str | None = "ro-1",
) -> OrderRequest:
    """A reduce_only MARKET order on Aster (qty as a decimal string)."""
    return OrderRequest(
        symbol=Symbol(symbol),
        exchange=ASTER_EXCHANGE,
        side=side,
        quantity=Quantity(Decimal(qty)),
        order_type=OrderType.MARKET,
        limit_price=None,
        client_order_id=client_id,
        reduce_only=True,
    )


class TestReduceOnlyGuard:
    @pytest.mark.asyncio
    async def test_sell_against_flat_places_nothing_and_rejects(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0"}])
        api.new_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_reduce_request(Side.SHORT, "0.01"))

        assert result.status is OrderStatus.REJECTED
        api.new_order.assert_not_awaited()  # the oversell-causing send is suppressed

    @pytest.mark.asyncio
    async def test_buy_against_no_short_places_nothing_and_rejects(self) -> None:
        gw, api = _make_gateway()
        # Position is LONG; a reduce_only BUY would *add* to it, not reduce.
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0.01"}])
        api.new_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_reduce_request(Side.LONG, "0.01"))

        assert result.status is OrderStatus.REJECTED
        api.new_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sell_clamps_to_live_long(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0.004"}])
        api.new_order = AsyncMock(return_value=_filled_aster_response(executedQty="0.004"))

        await gw.place_order(_reduce_request(Side.SHORT, "0.01"))

        call = api.new_order.call_args
        assert Decimal(call.kwargs["quantity"]) == Decimal("0.004")

    @pytest.mark.asyncio
    async def test_buy_clamps_to_live_short(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "-0.004"}])
        api.new_order = AsyncMock(return_value=_filled_aster_response(executedQty="0.004"))

        await gw.place_order(_reduce_request(Side.LONG, "0.01"))

        call = api.new_order.call_args
        assert Decimal(call.kwargs["quantity"]) == Decimal("0.004")

    @pytest.mark.asyncio
    async def test_within_position_sends_full_quantity(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0.01"}])
        api.new_order = AsyncMock(return_value=_filled_aster_response(executedQty="0.004"))

        await gw.place_order(_reduce_request(Side.SHORT, "0.004"))

        call = api.new_order.call_args
        assert Decimal(call.kwargs["quantity"]) == Decimal("0.004")

    @pytest.mark.asyncio
    async def test_fetch_error_fails_open_and_sends_unclamped(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(side_effect=RuntimeError("network"))
        api.new_order = AsyncMock(return_value=_filled_aster_response())

        result = await gw.place_order(_reduce_request(Side.SHORT, "0.001"))

        assert result.status is OrderStatus.FILLED
        api.new_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_non_reduce_only_order_skips_guard(self) -> None:
        gw, api = _make_gateway()
        api.position_risk = AsyncMock(return_value=[{"symbol": "BTCUSDT", "positionAmt": "0"}])
        api.new_order = AsyncMock(return_value=_new_aster_response())

        await gw.place_order(_buy_btc_request())  # reduce_only defaults False

        api.position_risk.assert_not_awaited()  # opens never pay the guard's fetch
        api.new_order.assert_awaited_once()


class TestPlaceOrderImmediateLimit:
    @staticmethod
    def _ioc_request(client_id: str = "ioc-1") -> OrderRequest:
        from bot.application.dto.order import OrderTimeInForce

        return OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000")),
            client_order_id=client_id,
            time_in_force=OrderTimeInForce.IOC,
        )

    @pytest.mark.asyncio
    async def test_ioc_requests_a_synchronous_fill_and_passes_tif(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_filled_aster_response(clientOrderId="ioc-1"))

        result = await gw.place_order(self._ioc_request())

        call = api.new_order.call_args
        assert call.kwargs["new_order_resp_type"] == "RESULT"
        assert call.kwargs["time_in_force"] == "IOC"
        assert result.status == OrderStatus.FILLED

    @pytest.mark.asyncio
    async def test_ioc_new_then_expired_with_fills_is_a_partial(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(return_value=_new_aster_response(clientOrderId="ioc-1"))
        api.query_order = AsyncMock(
            return_value=_filled_aster_response(
                clientOrderId="ioc-1", status="EXPIRED", executedQty="0.0004", avgPrice="49990"
            )
        )

        result = await gw.place_order(self._ioc_request())

        assert result.status == OrderStatus.PARTIALLY_FILLED
        assert result.filled_quantity == Quantity(Decimal("0.0004"))
        assert result.fill_price == Price(Decimal("49990"))

    @pytest.mark.asyncio
    async def test_ioc_expired_unfilled_is_cancelled(self) -> None:
        gw, api = _make_gateway()
        api.new_order = AsyncMock(
            return_value=_new_aster_response(clientOrderId="ioc-1", status="EXPIRED", executedQty="0")
        )
        api.query_order = AsyncMock()

        result = await gw.place_order(self._ioc_request())

        assert result.status == OrderStatus.CANCELLED
        assert result.filled_quantity == Quantity(Decimal(0))
        api.query_order.assert_not_awaited()
