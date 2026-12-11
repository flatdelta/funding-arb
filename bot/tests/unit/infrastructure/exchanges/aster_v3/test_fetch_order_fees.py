"""Tests for AsterV3Gateway.fetch_order_fees (v8)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.aster_v3.client import AsterAPIError
from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway


def _make_gateway() -> tuple[AsterV3Gateway, AsyncMock]:
    api = MagicMock()
    api.query_order = AsyncMock()
    api.user_trades = AsyncMock()
    return AsterV3Gateway(api=api), api


class TestAsterFetchOrderFees:
    @pytest.mark.asyncio
    async def test_sums_matching_commissions(self) -> None:
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345, "clientOrderId": "my-order"}
        api.user_trades.return_value = [
            {"orderId": 12345, "commission": "0.015", "commissionAsset": "USDT"},
            {"orderId": 12345, "commission": "0.020", "commissionAsset": "USDT"},
            {"orderId": 99999, "commission": "0.99", "commissionAsset": "USDT"},  # other
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            placed_at_ms=1_700_000_000_000,
        )

        assert result == Money(Decimal("0.035"))

    @pytest.mark.asyncio
    async def test_query_order_failure_returns_none(self) -> None:
        gw, api = _make_gateway()
        api.query_order.side_effect = AsterAPIError(-2013, "Order does not exist.")

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result is None
        api.user_trades.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_trades_failure_returns_none(self) -> None:
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.side_effect = AsterAPIError(-1003, "Too many requests")

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_empty_client_id_short_circuits(self) -> None:
        gw, api = _make_gateway()
        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="   ",
        )
        assert result is None
        api.query_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_trades_returns_none_not_zero(self) -> None:
        # "Not indexed yet", not "free" - a zero here would be stamped
        # EXCHANGE-authoritative and freeze the order's cost forever (see the
        # ccxt gateway's twin test).
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.return_value = []

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_no_matching_orderid_returns_none(self) -> None:
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.return_value = [
            {"orderId": 88888, "commission": "0.05", "commissionAsset": "USDT"},
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_since_passed_with_skew_tolerance(self) -> None:
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.return_value = []

        await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            placed_at_ms=1_700_000_000_000,
        )

        call_kwargs = api.user_trades.call_args.kwargs
        assert call_kwargs["start_time"] == 1_700_000_000_000 - 60_000

    @pytest.mark.asyncio
    async def test_non_usdt_commission_ignored(self) -> None:
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.return_value = [
            {"orderId": 12345, "commission": "0.025", "commissionAsset": "USDT"},
            {"orderId": 12345, "commission": "0.001", "commissionAsset": "BNB"},
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result == Money(Decimal("0.025"))

    @pytest.mark.asyncio
    async def test_string_orderid_compared_correctly(self) -> None:
        """Aster's orderId may be int or str across endpoints - compare as str."""
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": "12345"}  # str from query
        api.user_trades.return_value = [
            {"orderId": 12345, "commission": "0.025", "commissionAsset": "USDT"},  # int from trades
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result == Money(Decimal("0.025"))


# Fast path: exchange_order_id known (v8.3)


class TestAsterFastPathExchangeOrderId:
    @pytest.mark.asyncio
    async def test_skips_query_order_when_exchange_id_provided(self) -> None:
        """Caller has exchange_order_id (typical for FILLED orders) - skip the query_order API call."""
        gw, api = _make_gateway()
        api.user_trades.return_value = [
            {"orderId": 12345, "commission": "0.025", "commissionAsset": "USDT"},
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            exchange_order_id="12345",
        )

        assert result == Money(Decimal("0.025"))
        api.query_order.assert_not_awaited()  # Fast path - no resolution call.
        api.user_trades.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_falls_back_to_query_order_when_no_exchange_id(self) -> None:
        """Slow path preserved for ad-hoc callers without exchange_order_id."""
        gw, api = _make_gateway()
        api.query_order.return_value = {"orderId": 12345}
        api.user_trades.return_value = [
            {"orderId": 12345, "commission": "0.025", "commissionAsset": "USDT"},
        ]

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            # no exchange_order_id
        )

        assert result == Money(Decimal("0.025"))
        api.query_order.assert_awaited_once()
