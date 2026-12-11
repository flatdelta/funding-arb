from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.order import OrderSnapshot, OrderStatus
from bot.application.use_cases.reconcile_orders import (
    ReconcileOrdersUseCase,
)
from bot.domain.entities.order import Order
from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import LegRole, OrderState
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeExchangeGateway,
    FakeNotifier,
    FakeOrderFillRepository,
    FakeOrderRepository,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


NOW = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _unknown_order(
    *,
    leg_role: LegRole = LegRole.OPEN_LONG,
    exchange: str = "aster",
    position_id: PositionId | None = None,
    age_seconds: int = 120,
) -> Order:
    """Create an UNKNOWN order aged `age_seconds` before now."""
    o = Order.new_pending(
        leg_role=leg_role,
        exchange=Exchange(exchange),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG if "LONG" in leg_role.value.upper() else Side.SHORT,
        order_type="market",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=position_id,
        created_at=NOW - timedelta(seconds=age_seconds),
    )
    o.mark_unknown(
        error_code="timeout",
        error_message="transport",
        occurred_at=NOW - timedelta(seconds=age_seconds),
    )
    return o


def _snapshot(
    status: OrderStatus,
    *,
    client_order_id: str,
    fill_price: str | None = "60000",
    filled: str = "0.1",
) -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id=client_order_id,
        exchange_order_id="ex-1" if status is not OrderStatus.NOT_FOUND else None,
        exchange=Exchange("aster"),
        symbol=Symbol("BTCUSDT"),
        status=status,
        fill_price=Price(Decimal(fill_price)) if fill_price else None,
        filled_quantity=Quantity(Decimal(filled)) if status is OrderStatus.FILLED else Quantity(Decimal(0)),
        fees_paid=Money.usd("0.3") if status is OrderStatus.FILLED else Money.zero(),
        filled_at=NOW if status is OrderStatus.FILLED else None,
        observed_at=NOW,
    )


def _make_uc(
    *,
    orders: FakeOrderRepository,
    positions: FakePositionRepository,
    gateways: dict,
    notifier: FakeNotifier | None = None,
    order_fills: FakeOrderFillRepository | None = None,
):
    notifier = notifier or FakeNotifier()
    return ReconcileOrdersUseCase(
        uow_factory=make_uow_factory(positions, FakeTradeRepository(), orders, order_fills),
        gateways=gateways,
        notifier=notifier,
        clock=FakeClock(current=NOW),
    )


def _gw(exchange: str = "aster") -> FakeExchangeGateway:
    return FakeExchangeGateway(exchange_name=Exchange(exchange))


# Grace period


class TestGracePeriod:
    @pytest.mark.asyncio
    async def test_fresh_order_is_skipped(self) -> None:
        orders = FakeOrderRepository()
        fresh = _unknown_order(age_seconds=10)  # within 30s grace
        await orders.save(fresh)

        gw = _gw()
        uc = _make_uc(
            orders=orders,
            positions=FakePositionRepository(),
            gateways={Exchange("aster"): gw},
        )
        report = await uc.execute()

        assert not report.resolved
        assert not report.unresolved  # too fresh -> not even attempted
        assert len(gw.fetch_order_calls) == 0


# Order resolution per status


class TestOrderResolution:
    @pytest.mark.asyncio
    async def test_filled_resolves_order_to_filled(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order()
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.FILLED, client_order_id=o.client_order_id))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.resolved) == 1
        assert report.resolved[0].to_state is OrderState.FILLED

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.FILLED

    @pytest.mark.asyncio
    async def test_rejected_resolves_order_to_rejected(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order()
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.REJECTED, client_order_id=o.client_order_id, fill_price=None))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.resolved) == 1
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.REJECTED

    @pytest.mark.asyncio
    async def test_cancelled_resolves_order_to_cancelled(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order()
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.CANCELLED, client_order_id=o.client_order_id, fill_price=None))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        await uc.execute()

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.CANCELLED

    @pytest.mark.asyncio
    async def test_open_status_leaves_order_unknown(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order()
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.OPEN, client_order_id=o.client_order_id, fill_price=None))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert not report.resolved
        assert len(report.unresolved) == 1
        assert "still on exchange" in report.unresolved[0].reason
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.UNKNOWN  # unchanged

    @pytest.mark.asyncio
    async def test_not_found_within_grace_stays_unknown(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order(age_seconds=120)  # < 5 min grace
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.NOT_FOUND, client_order_id=o.client_order_id, fill_price=None))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert not report.resolved
        assert len(report.unresolved) == 1
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.UNKNOWN

    @pytest.mark.asyncio
    async def test_not_found_past_grace_resolves_to_failed(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order(age_seconds=600)  # 10 min > 5 min grace
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.NOT_FOUND, client_order_id=o.client_order_id, fill_price=None))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.resolved) == 1
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.FAILED

    @pytest.mark.asyncio
    async def test_transport_error_leaves_order_unknown(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order()
        await orders.save(o)

        gw = _gw()

        async def _raise(**kwargs):
            raise TimeoutError("t")

        gw.fetch_order = _raise  # type: ignore[method-assign]

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert not report.resolved
        assert len(report.unresolved) == 1
        assert "fetch_order error" in report.unresolved[0].reason

    @pytest.mark.asyncio
    async def test_no_gateway_for_exchange_unresolved(self) -> None:
        orders = FakeOrderRepository()
        o = _unknown_order(exchange="lighter")  # no gateway configured
        await orders.save(o)

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={})
        report = await uc.execute()

        assert len(report.unresolved) == 1
        assert "no gateway" in report.unresolved[0].reason


# Position resolution


async def _seed_unknown_position_with_orders(
    orders: FakeOrderRepository,
    positions: FakePositionRepository,
    order_states: list[tuple[LegRole, OrderState]],
    order_age: timedelta = timedelta(minutes=10),
) -> Position:
    """Pre-seed a Position.UNKNOWN with orders already in given terminal states."""
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    pos.mark_unknown(occurred_at=NOW - order_age)
    await positions.save(pos)

    for role, state in order_states:
        o = Order.new_pending(
            leg_role=role,
            exchange=Exchange("aster") if "LONG" in role.value.upper() else Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG if "LONG" in role.value.upper() else Side.SHORT,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=pos.id,
            created_at=NOW - order_age,
        )
        # Walk into terminal state
        if state is OrderState.FILLED:
            o.mark_filled(
                exchange_order_id="x",
                fill_price=Price(Decimal("60000")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.usd("0.3"),
                occurred_at=NOW - order_age,
            )
        elif state is OrderState.REJECTED:
            o.mark_rejected(error_code="r", error_message=None, occurred_at=NOW)
        elif state is OrderState.CANCELLED:
            o.mark_submitted(exchange_order_id="x", occurred_at=NOW)
            o.mark_cancelled(occurred_at=NOW)
        elif state is OrderState.FAILED:
            o.mark_unknown(error_code="t", error_message=None, occurred_at=NOW)
            o.mark_failed(error_code="f", error_message=None, occurred_at=NOW)
        # (UNKNOWN: leave as-is; order.state is already UNKNOWN after the last
        # mark_unknown call above, except orders start PENDING so we need mark_unknown)
        elif state is OrderState.UNKNOWN:
            o.mark_unknown(error_code="t", error_message=None, occurred_at=NOW)
        await orders.save(o)

    return pos


class TestPositionResolution:
    @pytest.mark.asyncio
    async def test_all_orders_terminal_no_fills_downgrades_to_failed(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.REJECTED),
                (LegRole.OPEN_SHORT, OrderState.REJECTED),
            ],
        )

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): _gw()})
        report = await uc.execute()

        assert pos.id in report.positions_resolved_to_failed
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.FAILED

    @pytest.mark.asyncio
    async def test_rollback_filled_cleanly_downgrades_to_failed(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.REJECTED),
                (LegRole.ROLLBACK_LONG, OrderState.FILLED),
            ],
        )

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): _gw()})
        report = await uc.execute()

        assert pos.id in report.positions_resolved_to_failed
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.FAILED

    @pytest.mark.asyncio
    async def test_dangling_naked_leg_is_flagged(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.REJECTED),
                # No rollback - naked LONG leg dangling
            ],
        )

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): _gw()})
        report = await uc.execute()

        assert not report.positions_resolved_to_failed
        assert len(report.positions_flagged_for_review) == 1
        flagged = report.positions_flagged_for_review[0]
        assert flagged.position_id == pos.id
        assert "dangling LONG" in flagged.reason
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.UNKNOWN  # stays UNKNOWN

    @pytest.mark.asyncio
    async def test_both_legs_filled_flagged_for_manual_resurrection(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.FILLED),
            ],
        )

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): _gw()})
        report = await uc.execute()

        assert len(report.positions_flagged_for_review) == 1
        assert "manual resurrection" in report.positions_flagged_for_review[0].reason
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.UNKNOWN

    @pytest.mark.asyncio
    async def test_non_terminal_orders_skipped_this_tick(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.UNKNOWN),  # still in flight
            ],
        )

        gw = _gw()
        # SHORT's fetch_order returns OPEN this tick -> stays unresolved
        short_order_cli = next(o for o in orders._by_id.values() if o.leg_role is LegRole.OPEN_SHORT).client_order_id
        gw_binance = _gw("binance")
        gw_binance.simulate_order(
            _snapshot(
                OrderStatus.OPEN,
                client_order_id=short_order_cli,
                fill_price=None,
            )
        )

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): gw, Exchange("binance"): gw_binance},
        )
        report = await uc.execute()

        # Position not touched - still some UNKNOWN orders
        assert not report.positions_resolved_to_failed
        assert len(report.positions_flagged_for_review) == 1
        assert "naked exposure" in report.positions_flagged_for_review[0].reason
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.UNKNOWN

    @pytest.mark.asyncio
    async def test_recent_unresolved_hedge_stays_quiet(self) -> None:
        """Inside the grace window the hedge may simply still be settling."""
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        pos = await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.UNKNOWN),
            ],
            order_age=timedelta(seconds=45),
        )

        short_order_cli = next(o for o in orders._by_id.values() if o.leg_role is LegRole.OPEN_SHORT).client_order_id
        gw_binance = _gw("binance")
        gw_binance.simulate_order(_snapshot(OrderStatus.OPEN, client_order_id=short_order_cli, fill_price=None))

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): _gw(), Exchange("binance"): gw_binance},
        )
        report = await uc.execute()

        assert not report.positions_flagged_for_review
        reloaded = await positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.state is PositionState.UNKNOWN


# Notifications


class TestNotifications:
    @pytest.mark.asyncio
    async def test_empty_tick_does_not_notify(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        notifier = FakeNotifier()

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): _gw()},
            notifier=notifier,
        )
        await uc.execute()

        assert notifier.sent == []

    @pytest.mark.asyncio
    async def test_flagged_position_sends_error_severity(self) -> None:
        orders = FakeOrderRepository()
        positions = FakePositionRepository()
        notifier = FakeNotifier()

        await _seed_unknown_position_with_orders(
            orders,
            positions,
            [
                (LegRole.OPEN_LONG, OrderState.FILLED),
                (LegRole.OPEN_SHORT, OrderState.REJECTED),
            ],
        )

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): _gw()},
            notifier=notifier,
        )
        await uc.execute()

        from bot.application.ports.notifier import Severity

        assert len(notifier.sent) == 1
        sev, msg = notifier.sent[0]
        assert sev is Severity.ERROR
        assert "manual review" in msg


def _limit_order(
    *,
    state: OrderState = OrderState.SUBMITTED,
    exchange: str = "aster",
    age_seconds: int = 0,
    filled_quantity: str | None = None,
) -> Order:
    """Build a LIMIT order in the requested state aged `age_seconds` before now."""
    created = NOW - timedelta(seconds=age_seconds)
    o = Order.new_pending(
        leg_role=LegRole.OPEN_LONG,
        exchange=Exchange(exchange),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG,
        order_type="limit",
        quantity=Quantity(Decimal("0.1")),
        limit_price=Price(Decimal("60000")),
        position_id=None,
        client_order_id=f"cli-{uuid.uuid4().hex[:8]}",
        created_at=created,
    )
    if state is OrderState.SUBMITTED:
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=created)
    elif state is OrderState.PARTIAL:
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=created)
        assert filled_quantity is not None
        o.mark_partial(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("60000")),
            filled_quantity=Quantity(Decimal(filled_quantity)),
            fees_paid=Money.zero(),
            occurred_at=created,
        )
    elif state is OrderState.UNKNOWN:
        o.mark_unknown(error_code="timeout", error_message="transport", occurred_at=created)
    return o


def _limit_cancel_snapshot(
    *,
    status: OrderStatus,
    client_order_id: str,
    filled: str = "0",
    fill_price: str | None = None,
) -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id=client_order_id,
        exchange_order_id="ex-1" if status is not OrderStatus.NOT_FOUND else None,
        exchange=Exchange("aster"),
        symbol=Symbol("BTCUSDT"),
        status=status,
        fill_price=Price(Decimal(fill_price)) if fill_price else None,
        filled_quantity=Quantity(Decimal(filled)),
        fees_paid=Money.zero(),
        filled_at=NOW if Decimal(filled) > 0 else None,
        observed_at=NOW,
    )


@pytest.mark.asyncio
class TestLimitNotFoundGrace:
    async def test_limit_not_found_within_extended_grace_stays_unknown(self) -> None:
        # 20 min old, default limit grace = 30 min -> stays UNKNOWN.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.UNKNOWN, age_seconds=20 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.NOT_FOUND, client_order_id=o.client_order_id, fill_price=None))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert not report.resolved
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.UNKNOWN

    async def test_limit_not_found_past_extended_grace_marks_failed(self) -> None:
        # 35 min old, default limit grace = 30 min -> marks FAILED.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.UNKNOWN, age_seconds=35 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.NOT_FOUND, client_order_id=o.client_order_id, fill_price=None))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert len(report.resolved) == 1
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.FAILED

    async def test_market_grace_unchanged_at_5_min(self) -> None:
        # MARKET NOT_FOUND at 6 min -> marks FAILED (legacy 5 min grace).
        orders = FakeOrderRepository()
        o = _unknown_order(age_seconds=6 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_snapshot(OrderStatus.NOT_FOUND, client_order_id=o.client_order_id, fill_price=None))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert len(report.resolved) == 1
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.FAILED


@pytest.mark.asyncio
class TestStaleLimitCleanup:
    async def test_stale_limit_cancelled_via_gateway(self) -> None:
        # SUBMITTED LIMIT older than 10 min default -> cancel_order called,
        # response CANCELLED -> order marked CANCELLED.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=15 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_limit_cancel_snapshot(status=OrderStatus.CANCELLED, client_order_id=o.client_order_id))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert len(gw.cancel_calls) == 1
        assert len(report.resolved) == 1
        assert report.resolved[0].to_state is OrderState.CANCELLED
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.CANCELLED

    async def test_stale_limit_filled_at_last_moment(self) -> None:
        # cancel_order races with a fill - gateway reports FILLED.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=15 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(
            _limit_cancel_snapshot(
                status=OrderStatus.FILLED,
                client_order_id=o.client_order_id,
                filled="0.1",
                fill_price="60000",
            )
        )
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        await uc.execute()

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.FILLED

    async def test_stale_limit_not_found_on_exchange_marked_cancelled(self) -> None:
        # cancel returns NOT_FOUND -> we treat as cancelled (no resting order
        # to leak from our POV).
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=15 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_limit_cancel_snapshot(status=OrderStatus.NOT_FOUND, client_order_id=o.client_order_id))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        await uc.execute()

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.CANCELLED

    async def test_stale_limit_still_open_left_for_next_sweep(self) -> None:
        # OPEN snapshot means cancel didn't land - retry next sweep.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=15 * 60)
        await orders.save(o)

        gw = _gw()
        gw.simulate_order(_limit_cancel_snapshot(status=OrderStatus.OPEN, client_order_id=o.client_order_id))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert not report.resolved
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.SUBMITTED  # unchanged

    async def test_stale_limit_cancel_transport_error_left_alone(self) -> None:
        # Network error during cancel - leave SUBMITTED for next sweep.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=15 * 60)
        await orders.save(o)

        gw = _gw()
        gw.next_cancel_exceptions.append(ConnectionError("net down"))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        report = await uc.execute()

        assert not report.resolved
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.state is OrderState.SUBMITTED

    async def test_fresh_limit_not_cancelled(self) -> None:
        # 2 min old SUBMITTED LIMIT < 10 min threshold -> no cancel call.
        orders = FakeOrderRepository()
        o = _limit_order(state=OrderState.SUBMITTED, age_seconds=2 * 60)
        await orders.save(o)

        gw = _gw()
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        await uc.execute()

        assert len(gw.cancel_calls) == 0

    async def test_stale_market_order_not_handled_by_limit_cleanup(self) -> None:
        # Stale MARKET order in SUBMITTED is not touched by the LIMIT- specific
        # cleanup path (different recovery model).
        orders = FakeOrderRepository()
        o = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=None,
            client_order_id="cli-market-1",
            created_at=NOW - timedelta(seconds=15 * 60),
        )
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=NOW - timedelta(seconds=15 * 60))
        await orders.save(o)

        gw = _gw()
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        await uc.execute()

        assert len(gw.cancel_calls) == 0


@pytest.mark.asyncio
class TestPartialFillVerification:
    async def test_aggregate_matches_no_action(self) -> None:
        # orders.filled_quantity == sum(order_fills.qty) -> no-op.
        orders = FakeOrderRepository()
        fills = FakeOrderFillRepository()
        o = _limit_order(state=OrderState.PARTIAL, filled_quantity="0.05")
        await orders.save(o)
        await fills.record_fill(
            OrderFill(
                id=OrderFillId.new(),
                order_id=o.id,
                price=Decimal("60000"),
                qty=Decimal("0.05"),
                fee_usd=Decimal("0.01"),
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id="ex-fill-1",
                filled_at=NOW,
                created_at=NOW,
            )
        )

        uc = _make_uc(
            orders=orders,
            positions=FakePositionRepository(),
            gateways={Exchange("aster"): _gw()},
            order_fills=fills,
        )
        await uc.execute()

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.filled_quantity == Quantity(Decimal("0.05"))

    async def test_per_fill_exceeds_aggregate_triggers_repair(self) -> None:
        # order_fills sum = 0.08, orders.filled_quantity = 0.05 -> repair to
        # 0.08.
        orders = FakeOrderRepository()
        fills = FakeOrderFillRepository()
        o = _limit_order(state=OrderState.PARTIAL, filled_quantity="0.05")
        await orders.save(o)
        for slice_qty, slice_id in [("0.05", "ex-fill-1"), ("0.03", "ex-fill-2")]:
            await fills.record_fill(
                OrderFill(
                    id=OrderFillId.new(),
                    order_id=o.id,
                    price=Decimal("60000"),
                    qty=Decimal(slice_qty),
                    fee_usd=Decimal("0.01"),
                    fee_currency="USDT",
                    is_maker=True,
                    exchange_fill_id=slice_id,
                    filled_at=NOW,
                    created_at=NOW,
                )
            )

        uc = _make_uc(
            orders=orders,
            positions=FakePositionRepository(),
            gateways={Exchange("aster"): _gw()},
            order_fills=fills,
        )
        await uc.execute()

        reloaded = await orders.get(o.id)
        assert reloaded is not None
        assert reloaded.filled_quantity == Quantity(Decimal("0.08"))

    async def test_aggregate_exceeds_per_fill_flagged_no_repair(self) -> None:
        # orders.filled_quantity = 0.07, fills sum = 0.05 -> log + flag, don't
        # fabricate missing fills.
        orders = FakeOrderRepository()
        fills = FakeOrderFillRepository()
        o = _limit_order(state=OrderState.PARTIAL, filled_quantity="0.07")
        await orders.save(o)
        await fills.record_fill(
            OrderFill(
                id=OrderFillId.new(),
                order_id=o.id,
                price=Decimal("60000"),
                qty=Decimal("0.05"),
                fee_usd=Decimal("0.01"),
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id="ex-fill-1",
                filled_at=NOW,
                created_at=NOW,
            )
        )

        uc = _make_uc(
            orders=orders,
            positions=FakePositionRepository(),
            gateways={Exchange("aster"): _gw()},
            order_fills=fills,
        )
        report = await uc.execute()

        assert any("per-fill sum" in u.reason and "aggregate" in u.reason for u in report.unresolved)
        reloaded = await orders.get(o.id)
        assert reloaded is not None
        # Aggregate unchanged - we don't lower it via reconcile.
        assert reloaded.filled_quantity == Quantity(Decimal("0.07"))

    async def test_no_partial_orders_no_op(self) -> None:
        # No PARTIAL orders at all -> no fill-aggregate work.
        orders = FakeOrderRepository()
        fills = FakeOrderFillRepository()

        uc = _make_uc(
            orders=orders,
            positions=FakePositionRepository(),
            gateways={Exchange("aster"): _gw()},
            order_fills=fills,
        )
        report = await uc.execute()

        assert report.is_empty
