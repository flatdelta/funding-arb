"""Unit tests for LiveExecutor."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRejectReason,
    OrderRequest,
    OrderResult,
    OrderSnapshot,
    OrderStatus,
    OrderType,
    SetLeverageResult,
)
from bot.application.services.maker_execution_policy import (
    LegSpec,
    MakerConfig,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.execution.live_executor import LiveExecutor


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)
BINANCE = Exchange("binance")
SYM = Symbol("BTCUSDT")


# Fakes


class FakeClock:
    """Manually-advanced clock."""

    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class FakeGateway:
    """Scripted gateway."""

    def __init__(
        self,
        *,
        exchange: Exchange = BINANCE,
        quote: MarketQuote | None = None,
        place_responses: Sequence[OrderResult | BaseException] = (),
        fetch_responses: Sequence[OrderSnapshot | BaseException] = (),
        cancel_response: OrderSnapshot | BaseException | None = None,
    ) -> None:
        self._exchange = exchange
        self._quote = quote or _make_quote()
        self._place_q: list[OrderResult | BaseException] = list(place_responses)
        self._fetch_q: list[OrderSnapshot | BaseException] = list(fetch_responses)
        self._cancel = cancel_response
        self.placed_requests: list[OrderRequest] = []
        self.fetch_calls = 0
        self.cancel_calls = 0

    @property
    def exchange(self) -> Exchange:
        return self._exchange

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        assert symbol == self._quote.symbol
        return self._quote

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self.placed_requests.append(request)
        if not self._place_q:
            raise AssertionError("FakeGateway.place_order: queue exhausted")
        item = self._place_q.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        self.cancel_calls += 1
        if self._cancel is None:
            raise AssertionError("FakeGateway.cancel_order: no response configured")
        if isinstance(self._cancel, BaseException):
            raise self._cancel
        return self._cancel

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        self.fetch_calls += 1
        if not self._fetch_q:
            raise AssertionError("FakeGateway.fetch_order: queue exhausted")
        item = self._fetch_q.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    # Unused methods to satisfy ExchangeGateway shape (duck-typed).
    async def fetch_positions(
        self,
    ) -> list[ExchangePosition]:  # pragma: no cover - unused in tests
        return []

    async def fetch_balance(self) -> Balance:  # pragma: no cover - unused in tests
        raise NotImplementedError

    async def set_leverage(self, **_: Any) -> SetLeverageResult:  # pragma: no cover - unused
        raise NotImplementedError

    async def fetch_order_fees(self, **_: Any) -> Money | None:  # pragma: no cover - unused
        raise NotImplementedError

    async def get_funding_payment_since(self, **_: Any) -> Money:  # pragma: no cover - unused
        raise NotImplementedError


# Test fixtures


def _make_quote(*, bid: str = "100", ask: str = "101", symbol: Symbol = SYM) -> MarketQuote:
    return MarketQuote(
        symbol=symbol,
        exchange=BINANCE,
        bid=Price(Decimal(bid)),
        ask=Price(Decimal(ask)),
        bid_quantity=Quantity(Decimal(10)),
        ask_quantity=Quantity(Decimal(10)),
        timestamp=T0,
    )


def _leg(*, side: Side = Side.LONG, qty: str = "10", exchange: Exchange = BINANCE) -> LegSpec:
    return LegSpec(
        side=side,
        symbol=SYM,
        exchange=exchange,
        quantity=Quantity(Decimal(qty)),
    )


def _order_result(
    request: OrderRequest,
    *,
    status: OrderStatus,
    filled_qty: str = "0",
    fill_price: str = "0",
    fees: str = "0",
    exch_oid: str = "ex-1",
    reject: OrderRejectReason | None = None,
    filled_at: datetime | None = T0,
) -> OrderResult:
    return OrderResult(
        request=request,
        status=status,
        fill_price=Price(Decimal(fill_price)) if Decimal(filled_qty) > 0 else None,
        filled_quantity=Quantity(Decimal(filled_qty)),
        fees_paid=Money(Decimal(fees)),
        exchange_order_id=exch_oid if status is not OrderStatus.REJECTED else None,
        filled_at=filled_at if Decimal(filled_qty) > 0 else None,
        reject_reason=reject,
    )


def _order_snapshot(
    *,
    status: OrderStatus,
    filled_qty: str = "0",
    fill_price: str = "0",
    fees: str = "0",
    exch_oid: str = "ex-1",
    client_oid: str = "cli-1",
) -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id=client_oid,
        exchange_order_id=exch_oid,
        exchange=BINANCE,
        symbol=SYM,
        status=status,
        fill_price=Price(Decimal(fill_price)) if Decimal(filled_qty) > 0 else None,
        filled_quantity=Quantity(Decimal(filled_qty)),
        fees_paid=Money(Decimal(fees)),
        filled_at=T0 if Decimal(filled_qty) > 0 else None,
        observed_at=T0,
    )


def _request(*, limit: bool = True) -> OrderRequest:
    """Stub OrderRequest used only inside fake responses (since OrderResult embeds the request it
    answers to).
    """
    return OrderRequest(
        symbol=SYM,
        exchange=BINANCE,
        side=Side.LONG,
        quantity=Quantity(Decimal(10)),
        order_type=OrderType.LIMIT if limit else OrderType.MARKET,
        limit_price=Price(Decimal("100.95")) if limit else None,
    )


# Tests: single-leg state machine


@pytest.mark.asyncio
class TestLimitFillsAsMaker:
    async def test_immediate_fill_on_place(self) -> None:
        gw = FakeGateway(
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.95",
                    fees="0.01",
                )
            ],
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert result.total_filled_qty == Decimal(10)
        assert result.total_fees_usd == Decimal("0.01")
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is True
        # No fallback request issued.
        assert all(r.order_type is OrderType.LIMIT for r in gw.placed_requests)
        # Regression pin: exchange_order_id must be the venue's raw id, not the
        # synthetic `{exch_oid}-{slice_no}` form used for FillEvent uniqueness.
        assert result.exchange_order_id is not None
        assert "-" not in result.exchange_order_id or not result.exchange_order_id.endswith("-0")
        assert result.exchange_order_id != result.fills[0].exchange_fill_id

    async def test_limit_rests_then_polled_to_filled(self) -> None:
        gw = FakeGateway(
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
            ],
            fetch_responses=[
                _order_snapshot(status=OrderStatus.OPEN),
                _order_snapshot(
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.95",
                    fees="0.02",
                ),
            ],
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert result.total_filled_qty == Decimal(10)
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is True
        assert gw.fetch_calls == 2


@pytest.mark.asyncio
class TestPostOnlyWouldCrossFallback:
    async def test_post_only_would_cross_falls_to_market(self) -> None:
        gw = FakeGateway(
            place_responses=[
                # LIMIT rejected with WOULD_CROSS - executor must immediately
                # try MARKET for the full qty.
                _order_result(
                    _request(),
                    status=OrderStatus.REJECTED,
                    reject=OrderRejectReason.WOULD_CROSS,
                ),
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="101",
                    fees="0.04",
                    exch_oid="ex-mkt",
                ),
            ],
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is False  # taker (MARKET fallback)
        assert result.total_filled_qty == Decimal(10)
        # Second placed request must be MARKET for full qty.
        assert gw.placed_requests[1].order_type is OrderType.MARKET
        assert gw.placed_requests[1].quantity == Quantity(Decimal(10))


@pytest.mark.asyncio
class TestTimeoutThenFallback:
    async def test_timeout_cancels_and_falls_to_market(self) -> None:
        clock = FakeClock()
        gw = FakeGateway(
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="101",
                    fees="0.04",
                    exch_oid="ex-mkt",
                ),
            ],
            fetch_responses=[
                _order_snapshot(status=OrderStatus.OPEN),
            ],
            cancel_response=_order_snapshot(status=OrderStatus.CANCELLED),
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=clock, poll_interval_sec=0)

        # Make policy think >timeout has elapsed by the first poll: the
        # executor pulls elapsed = clock.now() - started_at, so jumping the
        # clock past the default 30s window forces CANCEL_AND_FALLBACK.
        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(35)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert gw.cancel_calls == 1
        # Fallback MARKET issued for full qty since no partial fills.
        assert gw.placed_requests[1].order_type is OrderType.MARKET
        assert gw.placed_requests[1].quantity == Quantity(Decimal(10))
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is False


@pytest.mark.asyncio
class TestPartialThenFallback:
    async def test_partial_fill_preserved_market_for_remainder(self) -> None:
        clock = FakeClock()
        gw = FakeGateway(
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="7",
                    fill_price="101",
                    fees="0.03",
                    exch_oid="ex-mkt",
                ),
            ],
            fetch_responses=[
                # First poll: 3 of 10 filled at maker price.
                _order_snapshot(
                    status=OrderStatus.PARTIALLY_FILLED,
                    filled_qty="3",
                    fill_price="100.95",
                    fees="0.01",
                ),
            ],
            cancel_response=_order_snapshot(
                status=OrderStatus.CANCELLED,
                filled_qty="3",
                fill_price="100.95",
                fees="0.01",
            ),
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=clock, poll_interval_sec=0)

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(35)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert result.total_filled_qty == Decimal(10)
        # Fallback MARKET should target only the remaining 7.
        assert gw.placed_requests[1].order_type is OrderType.MARKET
        assert gw.placed_requests[1].quantity == Quantity(Decimal(7))
        # Maker + taker fills.
        kinds = [f.is_maker for f in result.fills]
        assert True in kinds and False in kinds


@pytest.mark.asyncio
class TestGatewayErrors:
    async def test_place_transport_error_marks_failed(self) -> None:
        gw = FakeGateway(place_responses=[ConnectionError("boom")])
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "failed"
        assert result.error is not None
        assert "transport_error" in result.error

    async def test_unknown_rejection_marks_failed(self) -> None:
        # Not WOULD_CROSS - no fallback.
        gw = FakeGateway(
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.REJECTED,
                    reject=OrderRejectReason.UNKNOWN,
                )
            ]
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "failed"
        assert "limit_rejected" in (result.error or "")

    async def test_poll_transport_error_marks_failed(self) -> None:
        gw = FakeGateway(
            place_responses=[_order_result(_request(), status=OrderStatus.OPEN)],
            fetch_responses=[ConnectionError("net down")],
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "failed"
        assert "poll_transport_error" in (result.error or "")

    async def test_cancel_transport_error_marks_failed(self) -> None:
        clock = FakeClock()
        gw = FakeGateway(
            place_responses=[_order_result(_request(), status=OrderStatus.OPEN)],
            fetch_responses=[_order_snapshot(status=OrderStatus.OPEN)],
            cancel_response=ConnectionError("cancel net down"),
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=clock, poll_interval_sec=0)

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(35)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "failed"
        assert "cancel_transport_error" in (result.error or "")

    async def test_market_fallback_transport_error_marks_failed(self) -> None:
        clock = FakeClock()
        gw = FakeGateway(
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                ConnectionError("market net down"),
            ],
            fetch_responses=[_order_snapshot(status=OrderStatus.OPEN)],
            cancel_response=_order_snapshot(status=OrderStatus.CANCELLED),
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=clock, poll_interval_sec=0)

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(35)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "failed"
        assert "market_fallback_transport_error" in (result.error or "")

    async def test_market_fallback_rejected_marks_failed(self) -> None:
        clock = FakeClock()
        gw = FakeGateway(
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.REJECTED,
                    reject=OrderRejectReason.UNKNOWN,
                ),
            ],
            fetch_responses=[_order_snapshot(status=OrderStatus.OPEN)],
            cancel_response=_order_snapshot(status=OrderStatus.CANCELLED),
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=clock, poll_interval_sec=0)

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(35)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "failed"
        assert "market_fallback_rejected" in (result.error or "")


@pytest.mark.asyncio
class TestKillSwitch:
    async def test_disabled_goes_straight_to_market(self) -> None:
        gw = FakeGateway(
            place_responses=[
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="101",
                    fees="0.04",
                    exch_oid="ex-mkt",
                )
            ],
        )
        ex = LiveExecutor(gateways={BINANCE: gw}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig(enabled=False))

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert gw.placed_requests[0].order_type is OrderType.MARKET
        assert result.fills[0].is_maker is False


# Tests - execute_paired


@pytest.mark.asyncio
class TestExecutePaired:
    async def test_both_legs_fill_independently(self) -> None:
        long_gw = FakeGateway(
            exchange=BINANCE,
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.95",
                    fees="0.01",
                )
            ],
        )
        aster = Exchange("aster")
        short_gw = FakeGateway(
            exchange=aster,
            quote=_make_quote(),
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.05",
                    fees="0.01",
                )
            ],
        )
        ex = LiveExecutor(
            gateways={BINANCE: long_gw, aster: short_gw},
            clock=FakeClock(),
            poll_interval_sec=0,
        )

        long_res, short_res = await ex.execute_paired(
            _leg(side=Side.LONG, exchange=BINANCE),
            _leg(side=Side.SHORT, exchange=aster),
            MakerConfig(),
        )

        assert long_res.outcome == "filled"
        assert short_res.outcome == "filled"
        assert long_res.fallback_count == 0
        assert short_res.fallback_count == 0

    async def test_long_fills_first_then_short_escalated_to_market(self) -> None:
        """Sibling-filled + grace elapsed -> hedge_sync_override forces the laggard short into MARKET
        fallback.
        """
        clock = FakeClock()
        # Long fills immediately.
        long_gw = FakeGateway(
            exchange=BINANCE,
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.95",
                    fees="0.01",
                )
            ],
        )
        aster = Exchange("aster")
        short_gw = FakeGateway(
            exchange=aster,
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                # Fallback MARKET for remaining 10.
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100",
                    fees="0.04",
                    exch_oid="ex-short-mkt",
                ),
            ],
            fetch_responses=[
                _order_snapshot(status=OrderStatus.OPEN),
            ],
            cancel_response=_order_snapshot(status=OrderStatus.CANCELLED),
        )
        ex = LiveExecutor(
            gateways={BINANCE: long_gw, aster: short_gw},
            clock=clock,
            poll_interval_sec=0,
        )

        # Advance clock on every sleep so the grace window elapses fast.
        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(30)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            long_res, short_res = await ex.execute_paired(
                _leg(side=Side.LONG, exchange=BINANCE),
                _leg(side=Side.SHORT, exchange=aster),
                MakerConfig(),
            )
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert long_res.outcome == "filled"
        assert long_res.fallback_count == 0
        assert short_res.outcome == "filled"
        assert short_res.fallback_count == 1
        # The short's fallback MARKET was for full 10.
        assert short_gw.placed_requests[1].order_type is OrderType.MARKET

    async def test_short_fills_first_then_long_escalated_to_market(self) -> None:
        """Mirror of the long-first case: short fills, long is the laggard."""
        clock = FakeClock()
        long_gw = FakeGateway(
            exchange=BINANCE,
            place_responses=[
                _order_result(_request(), status=OrderStatus.OPEN),
                _order_result(
                    _request(limit=False),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="101",
                    fees="0.04",
                    exch_oid="ex-long-mkt",
                ),
            ],
            fetch_responses=[
                _order_snapshot(status=OrderStatus.OPEN),
            ],
            cancel_response=_order_snapshot(status=OrderStatus.CANCELLED),
        )
        aster = Exchange("aster")
        short_gw = FakeGateway(
            exchange=aster,
            place_responses=[
                _order_result(
                    _request(),
                    status=OrderStatus.FILLED,
                    filled_qty="10",
                    fill_price="100.05",
                    fees="0.01",
                )
            ],
        )
        ex = LiveExecutor(
            gateways={BINANCE: long_gw, aster: short_gw},
            clock=clock,
            poll_interval_sec=0,
        )

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(30)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            long_res, short_res = await ex.execute_paired(
                _leg(side=Side.LONG, exchange=BINANCE),
                _leg(side=Side.SHORT, exchange=aster),
                MakerConfig(),
            )
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert short_res.outcome == "filled"
        assert short_res.fallback_count == 0
        assert long_res.outcome == "filled"
        assert long_res.fallback_count == 1
        assert long_gw.placed_requests[1].order_type is OrderType.MARKET
