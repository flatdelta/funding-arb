from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.order import OrderSnapshot, OrderStatus
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.retrying_gateway import RetryingGateway


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _snapshot() -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id="cli-1",
        exchange_order_id="ex-1",
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        status=OrderStatus.OPEN,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=ANCHOR,
    )


def _balance() -> Balance:
    return Balance(
        exchange=Exchange("binance"),
        total_equity=Money(Decimal("1000")),
        used_margin=Money(Decimal("200")),
        free_margin=Money(Decimal("800")),
        timestamp=ANCHOR,
    )


def _position() -> ExchangePosition:
    return ExchangePosition(
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        quantity=Quantity(Decimal("0.1")),
        entry_price=Price(Decimal("60000")),
        mark_price=Price(Decimal("60100")),
        unrealized_pnl=Money(Decimal(10)),
        leverage=Decimal(3),
        observed_at=ANCHOR,
    )


def _gateway(**method_overrides: Any) -> tuple[RetryingGateway, AsyncMock]:
    delegate = AsyncMock()
    delegate.exchange = Exchange("binance")
    for name, value in method_overrides.items():
        setattr(delegate, name, value)
    return (
        RetryingGateway(
            delegate=delegate,
            max_retries=2,
            base_delay_sec=0.001,
            max_delay_sec=0.001,
        ),
        delegate,
    )


# Happy path forwarding


class TestForwarding:
    @pytest.mark.asyncio
    async def test_fetch_order_forwards(self) -> None:
        snap = _snapshot()
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.fetch_order = AsyncMock(return_value=snap)
        gw = RetryingGateway(delegate=delegate, max_retries=1)

        result = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert result is snap
        delegate.fetch_order.assert_awaited_once_with(
            symbol=Symbol("BTCUSDT"),
            client_order_id="cli-1",
            exchange_order_id=None,
        )

    @pytest.mark.asyncio
    async def test_cancel_order_forwards(self) -> None:
        snap = _snapshot()
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.cancel_order = AsyncMock(return_value=snap)
        gw = RetryingGateway(delegate=delegate, max_retries=1)

        result = await gw.cancel_order(symbol=Symbol("BTCUSDT"), exchange_order_id="ex-1")
        assert result is snap

    @pytest.mark.asyncio
    async def test_fetch_positions_forwards(self) -> None:
        positions = [_position()]
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.fetch_positions = AsyncMock(return_value=positions)
        gw = RetryingGateway(delegate=delegate, max_retries=1)

        assert await gw.fetch_positions() == positions

    @pytest.mark.asyncio
    async def test_fetch_balance_forwards(self) -> None:
        bal = _balance()
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.fetch_balance = AsyncMock(return_value=bal)
        gw = RetryingGateway(delegate=delegate, max_retries=1)

        assert await gw.fetch_balance() is bal


# Retry behavior


class TestRetryOnTransportErrors:
    @pytest.mark.asyncio
    async def test_fetch_order_retries_on_timeout(self) -> None:
        snap = _snapshot()
        # First call times out, second succeeds.
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.fetch_order = AsyncMock(side_effect=[TimeoutError("t"), snap])
        gw = RetryingGateway(delegate=delegate, max_retries=3, base_delay_sec=0.001, max_delay_sec=0.001)

        result = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert result is snap
        assert delegate.fetch_order.await_count == 2

    @pytest.mark.asyncio
    async def test_cancel_order_raises_after_all_retries_fail(self) -> None:
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.cancel_order = AsyncMock(side_effect=TimeoutError("t"))
        gw = RetryingGateway(delegate=delegate, max_retries=2, base_delay_sec=0.001, max_delay_sec=0.001)

        with pytest.raises(TimeoutError):
            await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert delegate.cancel_order.await_count == 2

    @pytest.mark.asyncio
    async def test_fetch_positions_retries(self) -> None:
        delegate = AsyncMock()
        delegate.exchange = Exchange("binance")
        delegate.fetch_positions = AsyncMock(side_effect=[ConnectionError("down"), [_position()]])
        gw = RetryingGateway(delegate=delegate, max_retries=3, base_delay_sec=0.001, max_delay_sec=0.001)

        result = await gw.fetch_positions()
        assert len(result) == 1
        assert delegate.fetch_positions.await_count == 2
