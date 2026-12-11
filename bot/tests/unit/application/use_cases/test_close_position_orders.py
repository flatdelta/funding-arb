"""Tests for Order persistence in ClosePositionUseCase."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.order import OrderResult, OrderStatus
from bot.application.use_cases.close_position import (
    Closed,
    CloseFailure,
    ClosePositionUseCase,
    CloseRequest,
)
from bot.domain.entities.order_types import LegRole, OrderState
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionId, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeNotifier,
    FakeOrderRepository,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position() -> Position:
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            price=Price.of("60000"),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.1")),
            price=Price.of("60010"),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=ANCHOR,
    )
    pos.pull_events()
    return pos


def _build_uc(gateways, positions, trades, orders: FakeOrderRepository):
    return ClosePositionUseCase(
        uow_factory=make_uow_factory(positions, trades, orders),
        gateways=gateways,
        event_bus=FakeEventBus(),
        notifier=FakeNotifier(),
        clock=FakeClock(current=ANCHOR + timedelta(hours=2)),
        fee_provider=FakeFeeProvider(),
    )


def _gateways():
    return {
        Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
    }


def _filled_result(price: str = "59995") -> OrderResult:
    return OrderResult(
        request=None,  # type: ignore[arg-type]
        status=OrderStatus.FILLED,
        fill_price=Price(Decimal(price)),
        filled_quantity=Quantity(Decimal("0.1")),
        fees_paid=Money.usd("0.3"),
        exchange_order_id="ex-close",
        filled_at=ANCHOR + timedelta(hours=2),
    )


def _rejected_result() -> OrderResult:
    return OrderResult(
        request=None,  # type: ignore[arg-type]
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
    )


# Happy path: both close legs fill


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_two_close_orders_persisted_filled(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()
        gws = _gateways()

        uc = _build_uc(gws, positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, Closed)
        all_orders = list(orders._by_id.values())
        assert len(all_orders) == 2
        by_role = {o.leg_role: o for o in all_orders}
        assert by_role[LegRole.CLOSE_LONG].state is OrderState.FILLED
        assert by_role[LegRole.CLOSE_SHORT].state is OrderState.FILLED
        assert by_role[LegRole.CLOSE_LONG].position_id == pos.id
        assert by_role[LegRole.CLOSE_SHORT].position_id == pos.id

        # Position is CLOSED after finalize
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.CLOSED

    @pytest.mark.asyncio
    async def test_pending_persisted_before_each_submit(self) -> None:
        """Each close leg must hit DB as PENDING before gateway call."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()

        uc = _build_uc(_gateways(), positions, FakeTradeRepository(), orders)
        await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        pending_saves = [s for s in orders.saves if s["state"] == "pending"]
        filled_saves = [s for s in orders.saves if s["state"] == "filled"]
        assert len(pending_saves) == 2
        # Each close leg may be saved more than once at the FILLED state: first
        # on the initial fill (mark_filled -> save), then again after
        # reconcile_order_fees applies the reconciled value.
        distinct_filled = {s["client_order_id"] for s in filled_saves}
        assert len(distinct_filled) == 2


# One leg rejected -> Position stays OPEN, CloseFailure


class TestOneLegRejected:
    @pytest.mark.asyncio
    async def test_long_close_rejected_keeps_position_open(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()
        gws = _gateways()
        gws[Exchange("aster")].next_order_results = [_rejected_result()]

        uc = _build_uc(gws, positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        # Both legs attempted: LONG rejected, SHORT filled (or attempted).
        assert by_role[LegRole.CLOSE_LONG].state is OrderState.REJECTED
        assert LegRole.CLOSE_SHORT in by_role
        # Position still OPEN for reconciler / next tick
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.OPEN

    @pytest.mark.asyncio
    async def test_short_close_rejected_keeps_position_open(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()
        gws = _gateways()
        gws[Exchange("binance")].next_order_results = [_rejected_result()]

        uc = _build_uc(gws, positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.CLOSE_LONG].state is OrderState.FILLED
        assert by_role[LegRole.CLOSE_SHORT].state is OrderState.REJECTED
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.OPEN


# Transport error on a close leg -> UNKNOWN order


class TestTransportError:
    @pytest.mark.asyncio
    async def test_long_leg_transport_error_marks_order_unknown(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()
        gws = _gateways()
        gws[Exchange("aster")].next_place_exceptions = [TimeoutError("timeout")]

        uc = _build_uc(gws, positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.CLOSE_LONG].state is OrderState.UNKNOWN
        assert by_role[LegRole.CLOSE_LONG].error_code == "TimeoutError"
        # SHORT leg still attempted (symmetric best-effort)
        assert LegRole.CLOSE_SHORT in by_role
        # Position stays OPEN - reconciler will retry
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.OPEN

    @pytest.mark.asyncio
    async def test_both_legs_transport_error(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()
        gws = _gateways()
        gws[Exchange("aster")].next_place_exceptions = [ConnectionError("down1")]
        gws[Exchange("binance")].next_place_exceptions = [ConnectionError("down2")]

        uc = _build_uc(gws, positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.CLOSE_LONG].state is OrderState.UNKNOWN
        assert by_role[LegRole.CLOSE_SHORT].state is OrderState.UNKNOWN
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.OPEN


# Missing / non-OPEN position -> 0 orders


class TestInvalidPosition:
    @pytest.mark.asyncio
    async def test_position_not_found_creates_no_orders(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        uc = _build_uc(_gateways(), positions, FakeTradeRepository(), orders)

        result = await uc.execute(CloseRequest(position_id=PositionId.generate(), reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        assert "not found" in result.reason
        assert len(orders._by_id) == 0

    @pytest.mark.asyncio
    async def test_already_closed_position_creates_no_orders(self) -> None:
        pos = _open_position()
        pos.close(
            long_exit_price=Price.of("60000"),
            short_exit_price=Price.of("60010"),
            reason=ExitReason.MANUAL,
            occurred_at=ANCHOR,
        )
        pos.pull_events()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()

        uc = _build_uc(_gateways(), positions, FakeTradeRepository(), orders)
        result = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        assert isinstance(result, CloseFailure)
        assert "closed" in result.reason.lower() or "not open" in result.reason
        assert len(orders._by_id) == 0


# Reference mid on close orders


class TestExitReferencePrice:
    """The mid the exit decision rested on must reach the close orders."""

    @pytest.mark.asyncio
    async def test_references_land_on_the_matching_legs(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()

        uc = _build_uc(_gateways(), positions, FakeTradeRepository(), orders)
        result = await uc.execute(
            CloseRequest(
                position_id=pos.id,
                reason=ExitReason.MANUAL,
                long_reference_price=Price(Decimal("101.5")),
                short_reference_price=Price(Decimal("102.25")),
            )
        )

        assert isinstance(result, Closed)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.CLOSE_LONG].reference_price == Price(Decimal("101.5"))
        assert by_role[LegRole.CLOSE_SHORT].reference_price == Price(Decimal("102.25"))

    @pytest.mark.asyncio
    async def test_absent_reference_stays_none(self) -> None:
        """Callers with no quote behind them record nothing, not zero."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        orders = FakeOrderRepository()

        uc = _build_uc(_gateways(), positions, FakeTradeRepository(), orders)
        await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))

        for order in orders._by_id.values():
            assert order.reference_price is None
