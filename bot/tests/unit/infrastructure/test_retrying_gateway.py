"""Tests for RetryingGateway - retry + circuit breaker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderRequest, OrderResult, OrderStatus, OrderType
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.retrying_gateway import (
    CircuitOpenError,
    RetryingGateway,
)


# Helpers

EXCH = Exchange("test_exch")
SYM = Symbol("BTCUSDT")


class FlakyGateway:
    """Gateway that fails N times, then succeeds."""

    def __init__(self, *, fail_count: int = 2, fail_exc: type[Exception] = ConnectionError):
        self.exchange = EXCH
        self._fail_count = fail_count
        self._fail_exc = fail_exc
        self._calls = 0

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        self._calls += 1
        if self._calls <= self._fail_count:
            raise self._fail_exc(f"simulated failure #{self._calls}")
        return MarketQuote(
            symbol=symbol,
            exchange=EXCH,
            bid=Price.of("99"),
            ask=Price.of("101"),
            bid_quantity=Quantity(Decimal("10")),
            ask_quantity=Quantity(Decimal("10")),
            timestamp=datetime(2026, 4, 19, tzinfo=UTC),
        )

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self._calls += 1
        if self._calls <= self._fail_count:
            raise self._fail_exc(f"simulated failure #{self._calls}")
        return OrderResult(
            request=request,
            status=OrderStatus.FILLED,
            fill_price=Price.of("100"),
            filled_quantity=request.quantity,
            fees_paid=Money.zero(),
            exchange_order_id="test-1",
            filled_at=datetime(2026, 4, 19, tzinfo=UTC),
        )

    async def get_funding_payment_since(self, *, symbol: Symbol, since_exchange_order_id: str) -> Money:
        return Money.zero()


class AlwaysFailGateway:
    """Gateway that always fails with a transport error."""

    def __init__(self):
        self.exchange = EXCH
        self.call_count = 0

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        self.call_count += 1
        raise ConnectionError("always fails")

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self.call_count += 1
        raise ConnectionError("always fails")


# Tests


@pytest.mark.asyncio
async def test_retry_succeeds_after_transient_failure():
    delegate = FlakyGateway(fail_count=2)
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=3,
        base_delay_sec=0.01,
    )

    quote = await gw.get_quote(SYM)
    assert quote.bid.value == Decimal("99")
    assert delegate._calls == 3  # 2 failures + 1 success


@pytest.mark.asyncio
async def test_retry_exhausted_raises():
    delegate = FlakyGateway(fail_count=5)
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=3,
        base_delay_sec=0.01,
    )

    with pytest.raises(ConnectionError):
        await gw.get_quote(SYM)

    assert delegate._calls == 3  # tried 3 times


@pytest.mark.asyncio
async def test_no_retry_on_non_transport_error():
    """ValueError is not in the retryable set - should raise immediately."""

    class BadGateway:
        exchange = EXCH

        async def get_quote(self, symbol: Symbol) -> MarketQuote:
            raise ValueError("not a transport error")

    gw = RetryingGateway(
        delegate=BadGateway(),
        max_retries=3,
        base_delay_sec=0.01,
    )

    with pytest.raises(ValueError, match="not a transport"):
        await gw.get_quote(SYM)


@pytest.mark.asyncio
async def test_retry_on_ccxt_request_timeout():
    """ccxt.RequestTimeout (raised by ccxt's REST client on network timeout) must be retryable."""
    import ccxt

    calls: list[int] = []

    class CcxtTimingOutGateway:
        exchange = EXCH

        async def get_quote(self, symbol: Symbol) -> MarketQuote:
            calls.append(1)
            if len(calls) < 3:
                raise ccxt.RequestTimeout("binanceusdm GET /fapi/v3/account timed out")
            # Third attempt succeeds - same shape as FlakyGateway's happy path.
            return MarketQuote(
                symbol=symbol,
                exchange=EXCH,
                bid=Price(Decimal("99")),
                ask=Price(Decimal("101")),
                bid_quantity=Quantity(Decimal("1")),
                ask_quantity=Quantity(Decimal("1")),
                timestamp=datetime(2026, 5, 17, tzinfo=UTC),
            )

    gw = RetryingGateway(
        delegate=CcxtTimingOutGateway(),
        max_retries=3,
        base_delay_sec=0.01,
    )

    quote = await gw.get_quote(SYM)
    assert quote.bid.value == Decimal("99")
    assert len(calls) == 3  # 2 timeouts + 1 success - was 1 without the fix


@pytest.mark.asyncio
async def test_circuit_breaker_trips():
    delegate = AlwaysFailGateway()
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=1,
        base_delay_sec=0.001,
        max_consecutive_failures=3,
        circuit_open_seconds=60.0,
    )

    # Trip the circuit breaker: 3 failures (each call = 1 retry = 1 failure)
    for _ in range(3):
        with pytest.raises(ConnectionError):
            await gw.get_quote(SYM)

    # Now the circuit should be open - raises CircuitOpenError
    with pytest.raises(CircuitOpenError):
        await gw.get_quote(SYM)


@pytest.mark.asyncio
async def test_circuit_breaker_recovers():
    delegate = FlakyGateway(fail_count=3)
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=1,
        base_delay_sec=0.001,
        max_consecutive_failures=3,
        circuit_open_seconds=0.01,  # very short for test
    )

    # Trip circuit
    for _ in range(3):
        with pytest.raises(ConnectionError):
            await gw.get_quote(SYM)

    # Wait for circuit to half-open
    await asyncio.sleep(0.02)

    # Next call should go through (delegate now succeeds after 3 failures)
    quote = await gw.get_quote(SYM)
    assert quote.bid.value == Decimal("99")


@pytest.mark.asyncio
async def test_success_resets_failure_counter():
    delegate = FlakyGateway(fail_count=1)
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=2,
        base_delay_sec=0.001,
        max_consecutive_failures=5,
    )

    # First call: 1 fail + 1 success = counter reset
    await gw.get_quote(SYM)
    assert gw._consecutive_failures == 0


@pytest.mark.asyncio
async def test_place_order_retries():
    delegate = FlakyGateway(fail_count=1)
    gw = RetryingGateway(
        delegate=delegate,
        max_retries=3,
        base_delay_sec=0.001,
    )

    req = OrderRequest(
        symbol=SYM,
        exchange=EXCH,
        side=Side.LONG,
        quantity=Quantity(Decimal("1")),
        order_type=OrderType.MARKET,
    )
    result = await gw.place_order(req)
    assert result.status is OrderStatus.FILLED


@pytest.mark.asyncio
async def test_proxy_attribute_forwarding():
    """Non-protocol attributes (e.g. simulate_funding) are forwarded."""

    class GwWithExtra:
        exchange = EXCH
        extra_value = 42

    gw = RetryingGateway(delegate=GwWithExtra(), max_retries=1)
    assert gw.extra_value == 42
