"""Tests for CcxtLiveGateway.fetch_order_fees (v8)."""

from __future__ import annotations

import sys
from decimal import Decimal
from types import ModuleType
from unittest.mock import AsyncMock

import pytest


# Stub ccxt if absent - same approach as test_ccxt_set_leverage.
ccxt_module = sys.modules.get("ccxt")
if ccxt_module is None:
    ccxt_module = ModuleType("ccxt")

    class _ExchangeError(Exception): ...

    class _BadRequestError(_ExchangeError): ...

    class _BadSymbolError(_ExchangeError): ...

    class _InvalidOrderError(_ExchangeError): ...

    class _OrderNotFoundError(_ExchangeError): ...

    class _InsufficientFundsError(_ExchangeError): ...

    ccxt_module.ExchangeError = _ExchangeError
    ccxt_module.BadRequest = _BadRequestError
    ccxt_module.BadSymbol = _BadSymbolError
    ccxt_module.InvalidOrder = _InvalidOrderError
    ccxt_module.OrderNotFound = _OrderNotFoundError
    ccxt_module.InsufficientFunds = _InsufficientFundsError
    sys.modules["ccxt"] = ccxt_module

from bot.domain.value_objects.money import Money  # noqa: E402
from bot.domain.value_objects.symbol import Exchange, Symbol  # noqa: E402
from bot.infrastructure.exchanges.ccxt_live_gateway import CcxtLiveGateway  # noqa: E402


def _make_gateway() -> tuple[CcxtLiveGateway, AsyncMock]:
    client = AsyncMock()
    gw = CcxtLiveGateway(exchange=Exchange("binance"), client=client)
    return gw, client


def _trade(*, client_id: str, fee_cost: str, currency: str = "USDT") -> dict:
    return {
        "info": {"clientOrderId": client_id},
        "fee": {"cost": fee_cost, "currency": currency},
    }


class TestCcxtFetchOrderFees:
    @pytest.mark.asyncio
    async def test_sums_matching_trades(self) -> None:
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                _trade(client_id="my-order", fee_cost="0.012"),
                _trade(client_id="my-order", fee_cost="0.013"),
                _trade(client_id="other", fee_cost="0.99"),  # ignored
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            placed_at_ms=1_700_000_000_000,
        )

        assert result == Money(Decimal("0.025"))
        # since= passed with 1-min skew tolerance.
        call_kwargs = client.fetch_my_trades.call_args.kwargs
        assert call_kwargs["since"] == 1_700_000_000_000 - 60_000

    @pytest.mark.asyncio
    async def test_no_matching_trades_returns_none(self) -> None:
        """Unknown order -> distinct from "matched but zero" - returns None."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(return_value=[_trade(client_id="someone-else", fee_cost="0.05")])

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            placed_at_ms=1_700_000_000_000,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_empty_trade_list_returns_none_not_zero(self) -> None:
        """An empty list means "ask again", not "this order was free"."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(return_value=[])

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            placed_at_ms=1_700_000_000_000,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_business_error_returns_none(self) -> None:
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(side_effect=ccxt_module.BadRequest("rate limit exceeded"))

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_transport_error_propagates(self) -> None:
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(side_effect=ConnectionError("dns"))

        with pytest.raises(ConnectionError):
            await gw.fetch_order_fees(
                symbol=Symbol("BTCUSDT"),
                client_order_id="my-order",
            )

    @pytest.mark.asyncio
    async def test_non_settlement_currency_skipped(self) -> None:
        """Fees in BNB on Binance - skip rather than mix currencies."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                _trade(client_id="my-order", fee_cost="0.01", currency="USDT"),
                _trade(client_id="my-order", fee_cost="0.0005", currency="BNB"),
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        # Only USDT fee summed.
        assert result == Money(Decimal("0.01"))

    @pytest.mark.asyncio
    async def test_okx_clordid_field_matched(self) -> None:
        """OKX uses 'clOrdId' rather than Binance's 'clientOrderId'."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                {
                    "info": {"clOrdId": "my-order"},
                    "fee": {"cost": "0.025", "currency": "USDT"},
                },
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
        )

        assert result == Money(Decimal("0.025"))


# exchange_order_id fast-path (v8.3)
# Binance's userTrades does not echo clientOrderId on trade rows, only orderId.


def _binance_trade(*, order_id: str, fee_cost: str) -> dict:
    """Binance trade shape: orderId in info, no clientOrderId."""
    return {
        "order": order_id,  # CCXT-unified field
        "info": {"orderId": int(order_id), "id": "trade-1"},
        "fee": {"cost": fee_cost, "currency": "USDT"},
    }


class TestCcxtFetchOrderFeesByExchangeOrderId:
    @pytest.mark.asyncio
    async def test_binance_match_by_exchange_order_id(self) -> None:
        """Binance trades only have orderId."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                _binance_trade(order_id="12345", fee_cost="0.024"),
                _binance_trade(order_id="99999", fee_cost="0.99"),  # other order
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            exchange_order_id="12345",
        )

        assert result == Money(Decimal("0.024"))

    @pytest.mark.asyncio
    async def test_binance_without_exchange_order_id_returns_none(self) -> None:
        """Pre-v8.3 behaviour preserved: without exchange_order_id, Binance trades (no clientOrderId)
        can't be matched.
        """
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(return_value=[_binance_trade(order_id="12345", fee_cost="0.024")])

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            # no exchange_order_id
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_exchange_order_id_matched_via_info_field(self) -> None:
        """Some CCXT versions don't populate trade.order; check info.orderId as backup."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                {
                    # no top-level "order" field
                    "info": {"orderId": 12345},
                    "fee": {"cost": "0.024", "currency": "USDT"},
                }
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            exchange_order_id="12345",
        )

        assert result == Money(Decimal("0.024"))

    @pytest.mark.asyncio
    async def test_okx_ordid_matched(self) -> None:
        """OKX uses 'ordId' in info; match against that."""
        gw, client = _make_gateway()
        client.fetch_my_trades = AsyncMock(
            return_value=[
                {
                    "order": None,
                    "info": {"ordId": "OK-12345", "clOrdId": "my-order"},
                    "fee": {"cost": "0.018", "currency": "USDT"},
                }
            ]
        )

        result = await gw.fetch_order_fees(
            symbol=Symbol("BTCUSDT"),
            client_order_id="my-order",
            exchange_order_id="OK-12345",
        )

        assert result == Money(Decimal("0.018"))
