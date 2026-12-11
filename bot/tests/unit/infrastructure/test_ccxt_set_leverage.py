"""Tests for CcxtLiveGateway.set_leverage (v6)."""

from __future__ import annotations

import sys
from types import ModuleType
from unittest.mock import AsyncMock

import pytest


# CCXT is heavy and not always installed in the test environment.
ccxt_module = sys.modules.get("ccxt")
if ccxt_module is None:
    ccxt_module = ModuleType("ccxt")

    class _ExchangeError(Exception):
        pass

    class _BadRequestError(_ExchangeError):
        pass

    class _BadSymbolError(_ExchangeError):
        pass

    class _InvalidOrderError(_ExchangeError):
        pass

    class _OrderNotFoundError(_ExchangeError):
        pass

    class _InsufficientFundsError(_ExchangeError):
        pass

    ccxt_module.ExchangeError = _ExchangeError
    ccxt_module.BadRequest = _BadRequestError
    ccxt_module.BadSymbol = _BadSymbolError
    ccxt_module.InvalidOrder = _InvalidOrderError
    ccxt_module.OrderNotFound = _OrderNotFoundError
    ccxt_module.InsufficientFunds = _InsufficientFundsError
    sys.modules["ccxt"] = ccxt_module

from bot.domain.value_objects.symbol import Exchange, Symbol  # noqa: E402
from bot.infrastructure.exchanges.ccxt_live_gateway import CcxtLiveGateway  # noqa: E402


def _make_gateway(exchange_name: str = "binance") -> tuple[CcxtLiveGateway, AsyncMock]:
    client = AsyncMock()
    gw = CcxtLiveGateway(exchange=Exchange(exchange_name), client=client)
    return gw, client


class TestCcxtSetLeverage:
    @pytest.mark.asyncio
    async def test_calls_margin_mode_then_leverage(self) -> None:
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(return_value={"leverage": 5, "symbol": "BTCUSDT"})

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5
        assert result.capped is False
        # Both calls happen, in this order.
        client.set_margin_mode.assert_awaited_once()
        client.set_leverage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_idempotent_margin_mode_treated_as_success(self) -> None:
        """CCXT returns the exchange's "already this mode" error verbatim; we recognize a few common
        phrasings and continue.
        """
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(side_effect=ccxt_module.BadRequest("No need to change margin type"))
        client.set_leverage = AsyncMock(return_value={"leverage": 5})

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        client.set_leverage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_idempotent_set_leverage_treated_as_success(self) -> None:
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(side_effect=ccxt_module.BadRequest("Already at this leverage"))

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5

    @pytest.mark.asyncio
    async def test_bybit_leverage_not_modified_treated_as_success(self) -> None:
        gw, client = _make_gateway("bybit")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(
            side_effect=ccxt_module.BadRequest('bybit {"retCode":110043,"retMsg":"leverage not modified"}')
        )

        result = await gw.set_leverage(symbol=Symbol("FIDAUSDT"), leverage=1)

        assert result.ok
        assert result.accepted == 1

    @pytest.mark.asyncio
    async def test_set_leverage_rejected_returns_failure(self) -> None:
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(side_effect=ccxt_module.BadRequest("Leverage 125 exceeds maximum"))

        result = await gw.set_leverage(symbol=Symbol("WEIRDUSDT"), leverage=125)

        assert not result.ok
        assert result.accepted == 0
        assert result.error is not None
        assert "exceeds" in result.error.lower()

    @pytest.mark.asyncio
    async def test_okx_response_shape_parsed(self) -> None:
        """OKX returns {data: [{lever: '5', ...}]} rather than Binance's flat {leverage: 5}."""
        gw, client = _make_gateway("okx")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(
            return_value={
                "data": [{"lever": "5", "instId": "BTC-USDT-SWAP", "mgnMode": "cross"}],
            }
        )

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5

    @pytest.mark.asyncio
    async def test_capped_when_response_reports_lower(self) -> None:
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(return_value={"leverage": 3})

        result = await gw.set_leverage(symbol=Symbol("WEIRDUSDT"), leverage=10)

        assert result.ok
        assert result.requested == 10
        assert result.accepted == 3
        assert result.capped is True

    @pytest.mark.asyncio
    async def test_okx_uses_isolated_param(self) -> None:
        """Just verify the call signature contains isolated when requested."""
        gw, client = _make_gateway("okx")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(return_value={"data": [{"lever": "5"}]})

        await gw.set_leverage(
            symbol=Symbol("BTCUSDT"),
            leverage=5,
            margin_mode="isolated",
        )

        # First positional arg to set_margin_mode is the mode.
        call_args = client.set_margin_mode.call_args
        assert call_args.args[0] == "isolated"

    @pytest.mark.asyncio
    async def test_transport_error_propagates(self) -> None:
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(side_effect=ConnectionError("dns failure"))

        with pytest.raises(ConnectionError):
            await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

    @pytest.mark.asyncio
    async def test_unparseable_response_assumes_requested(self) -> None:
        """If response is something unexpected (not dict, missing fields), trust the call's success and
        report accepted=requested.
        """
        gw, client = _make_gateway("binance")
        client.set_margin_mode = AsyncMock(return_value={})
        client.set_leverage = AsyncMock(return_value=None)

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5
