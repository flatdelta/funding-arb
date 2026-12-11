"""Tests for the Order entity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import (
    TERMINAL_ORDER_STATES,
    LegRole,
    OrderId,
    OrderState,
)
from bot.domain.entities.position_types import PositionId
from bot.domain.errors import InvalidPositionTransitionError
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _make_pending(
    *,
    leg_role: LegRole = LegRole.OPEN_LONG,
    order_type: str = "market",
    limit_price: Price | None = None,
    position_id: PositionId | None = None,
    created_at: datetime = T0,
) -> Order:
    return Order.new_pending(
        leg_role=leg_role,
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG,
        order_type=order_type,
        quantity=Quantity(Decimal("0.1")),
        limit_price=limit_price,
        position_id=position_id,
        created_at=created_at,
    )


# OrderId


class TestOrderId:
    def test_generated_ids_are_unique(self):
        a = OrderId.generate()
        b = OrderId.generate()
        assert a != b

    def test_id_is_lowercased_and_stripped(self):
        oid = OrderId("  ABC-DEF  ")
        assert oid.value == "abc-def"

    def test_empty_id_raises(self):
        from bot.domain.errors import InvalidSymbolError

        with pytest.raises(InvalidSymbolError):
            OrderId("")
        with pytest.raises(InvalidSymbolError):
            OrderId("   ")


# Factory / construction


class TestConstruction:
    def test_new_pending_creates_pending_order(self):
        o = _make_pending()
        assert o.state is OrderState.PENDING
        assert o.filled_at is None
        assert o.submitted_at is None
        assert o.exchange_order_id is None
        assert o.fill_price is None
        assert o.filled_quantity is None
        assert o.fees_paid == Money.zero()
        assert o.error_code is None
        assert o.error_message is None
        # client_order_id defaults to id value
        assert o.client_order_id == o.id.value

    def test_new_pending_allocates_unique_ids(self):
        a = _make_pending()
        b = _make_pending()
        assert a.id != b.id
        assert a.client_order_id != b.client_order_id

    def test_explicit_ids_respected(self):
        oid = OrderId("fixed-id")
        o = Order.new_pending(
            id=oid,
            client_order_id="explicit-coid",
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        assert o.id == oid
        assert o.client_order_id == "explicit-coid"

    def test_position_id_nullable_at_pending(self):
        o = _make_pending(position_id=None)
        assert o.position_id is None

    def test_position_id_can_be_attached_later(self):
        o = _make_pending(position_id=None)
        pid = PositionId.generate()
        o.attach_position(pid)
        assert o.position_id == pid


# mark_submitted


class TestMarkSubmitted:
    def test_pending_to_submitted(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-123", occurred_at=T0)
        assert o.state is OrderState.SUBMITTED
        assert o.exchange_order_id == "ex-123"
        assert o.submitted_at == T0
        assert o.updated_at == T0

    def test_from_submitted_raises(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-123", occurred_at=T0)
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_submitted(exchange_order_id="ex-456", occurred_at=T0 + timedelta(seconds=1))

    def test_from_terminal_raises(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_filled(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("0.05"),
            occurred_at=T0 + timedelta(seconds=1),
        )
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0 + timedelta(seconds=2))


# mark_filled


class TestMarkFilled:
    def test_submitted_to_filled(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_filled(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("60000.12345")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("3.00"),
            occurred_at=T0 + timedelta(seconds=1),
        )
        assert o.state is OrderState.FILLED
        assert o.fill_price == Price(Decimal("60000.12345"))
        assert o.filled_quantity == Quantity(Decimal("0.1"))
        assert o.fees_paid == Money.usd("3.00")
        assert o.filled_at == T0 + timedelta(seconds=1)

    def test_pending_to_filled_direct(self):
        """Synchronous market orders (CCXT) can skip SUBMITTED."""
        o = _make_pending()
        o.mark_filled(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("0.05"),
            occurred_at=T0,
        )
        assert o.state is OrderState.FILLED
        # submitted_at is back-filled to the fill time
        assert o.submitted_at == T0

    def test_unknown_to_filled_via_reconciliation(self):
        o = _make_pending()
        o.mark_unknown(error_code="timeout", error_message="...", occurred_at=T0)
        o.mark_filled(
            exchange_order_id="ex-99",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("0.05"),
            occurred_at=T0 + timedelta(minutes=1),
        )
        assert o.state is OrderState.FILLED

    def test_from_rejected_raises(self):
        o = _make_pending()
        o.mark_rejected(error_code="E1", error_message="bad", occurred_at=T0)
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_filled(
                exchange_order_id="ex-1",
                fill_price=Price(Decimal("100")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.zero(),
                occurred_at=T0,
            )


# mark_rejected


class TestMarkRejected:
    def test_pending_to_rejected(self):
        o = _make_pending()
        o.mark_rejected(error_code="INSUFFICIENT_BALANCE", error_message="no funds", occurred_at=T0)
        assert o.state is OrderState.REJECTED
        assert o.error_code == "INSUFFICIENT_BALANCE"
        assert o.error_message == "no funds"

    def test_submitted_to_rejected(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_rejected(error_code="EXCHANGE_HALT", error_message=None, occurred_at=T0)
        assert o.state is OrderState.REJECTED

    def test_unknown_to_rejected_via_reconciliation(self):
        o = _make_pending()
        o.mark_unknown(error_code="timeout", error_message=None, occurred_at=T0)
        o.mark_rejected(error_code="E", error_message=None, occurred_at=T0)
        assert o.state is OrderState.REJECTED

    def test_filled_to_rejected_raises(self):
        o = _make_pending()
        o.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_rejected(error_code="E", error_message=None, occurred_at=T0)


# mark_unknown / mark_failed


class TestMarkUnknownAndFailed:
    def test_pending_to_unknown_on_transport_error(self):
        o = _make_pending()
        o.mark_unknown(error_code="ReadTimeout", error_message="...", occurred_at=T0)
        assert o.state is OrderState.UNKNOWN
        assert o.error_code == "ReadTimeout"

    def test_submitted_to_unknown(self):
        o = _make_pending()
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_unknown(error_code="LostConn", error_message=None, occurred_at=T0)
        assert o.state is OrderState.UNKNOWN

    def test_unknown_to_failed(self):
        o = _make_pending()
        o.mark_unknown(error_code="t", error_message=None, occurred_at=T0)
        o.mark_failed(error_code="recon_exhausted", error_message="3 retries", occurred_at=T0)
        assert o.state is OrderState.FAILED

    def test_cannot_fail_from_pending(self):
        o = _make_pending()
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_failed(error_code="x", error_message=None, occurred_at=T0)

    def test_cannot_unknown_from_terminal(self):
        o = _make_pending()
        o.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_unknown(error_code="t", error_message=None, occurred_at=T0)


# mark_cancelled / mark_partial


class TestLimitOrderStates:
    def test_submitted_to_cancelled(self):
        o = _make_pending(order_type="limit", limit_price=Price(Decimal("100")))
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_cancelled(occurred_at=T0 + timedelta(seconds=5))
        assert o.state is OrderState.CANCELLED

    def test_submitted_to_partial(self):
        o = _make_pending(order_type="limit", limit_price=Price(Decimal("100")))
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_partial(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.05")),
            fees_paid=Money.usd("0.02"),
            occurred_at=T0 + timedelta(seconds=1),
        )
        assert o.state is OrderState.PARTIAL
        assert o.filled_quantity == Quantity(Decimal("0.05"))


# Terminal state classification


class TestApplyReconciledFilledQuantity:
    def _partial_order(self, *, filled: str = "0.05") -> Order:
        o = _make_pending(order_type="limit", limit_price=Price(Decimal("60000")))
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_partial(
            exchange_order_id="ex-1",
            fill_price=Price(Decimal("60000")),
            filled_quantity=Quantity(Decimal(filled)),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        return o

    def test_increases_filled_quantity_when_per_fill_ahead(self):
        o = self._partial_order(filled="0.05")
        applied = o.apply_reconciled_filled_quantity(
            filled_quantity=Quantity(Decimal("0.08")),
            occurred_at=T0 + timedelta(seconds=1),
        )
        assert applied is True
        assert o.filled_quantity == Quantity(Decimal("0.08"))

    def test_returns_false_when_new_value_not_greater(self):
        o = self._partial_order(filled="0.08")
        applied = o.apply_reconciled_filled_quantity(
            filled_quantity=Quantity(Decimal("0.08")),
            occurred_at=T0 + timedelta(seconds=1),
        )
        assert applied is False
        assert o.filled_quantity == Quantity(Decimal("0.08"))  # unchanged

    def test_rejected_on_non_terminal_state(self):
        o = _make_pending()  # PENDING - not FILLED/PARTIAL
        with pytest.raises(InvalidPositionTransitionError):
            o.apply_reconciled_filled_quantity(
                filled_quantity=Quantity(Decimal("0.05")),
                occurred_at=T0,
            )


class TestTerminalStates:
    @pytest.mark.parametrize(
        "terminal_state",
        [OrderState.FILLED, OrderState.PARTIAL, OrderState.REJECTED, OrderState.CANCELLED, OrderState.FAILED],
    )
    def test_is_terminal_true(self, terminal_state):
        assert terminal_state in TERMINAL_ORDER_STATES

    @pytest.mark.parametrize(
        "non_terminal",
        [OrderState.PENDING, OrderState.SUBMITTED, OrderState.UNKNOWN],
    )
    def test_is_terminal_false(self, non_terminal):
        assert non_terminal not in TERMINAL_ORDER_STATES

    def test_is_terminal_property(self):
        o = _make_pending()
        assert not o.is_terminal
        o.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        assert o.is_terminal


# attach_position allowed from any state


class TestAttachPosition:
    def test_attach_works_from_any_state(self):
        pid = PositionId.generate()

        # From PENDING
        o1 = _make_pending()
        o1.attach_position(pid)
        assert o1.position_id == pid

        # From SUBMITTED
        o2 = _make_pending()
        o2.mark_submitted(exchange_order_id="x", occurred_at=T0)
        o2.attach_position(pid)
        assert o2.position_id == pid

        # From terminal FILLED
        o3 = _make_pending()
        o3.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        o3.attach_position(pid)
        assert o3.position_id == pid


# Identity equality


class TestIdentity:
    def test_equality_by_id(self):
        oid = OrderId("abc")
        o1 = Order.new_pending(
            id=oid,
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        o2 = Order.new_pending(
            id=oid,
            leg_role=LegRole.CLOSE_LONG,  # different role - irrelevant for identity
            exchange=Exchange("okx"),
            symbol=Symbol("ETHUSDT"),
            side=Side.SHORT,
            order_type="market",
            quantity=Quantity(Decimal("2")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        assert o1 == o2
        assert hash(o1) == hash(o2)

    def test_different_ids_not_equal(self):
        a = _make_pending()
        b = _make_pending()
        assert a != b


class TestCancelledWithReason:
    """An IOC the venue cancelled unfilled records why on the order."""

    def test_reason_lands_on_the_error_fields(self):
        o = _make_pending(order_type="limit", limit_price=Price(Decimal("100")))
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_cancelled(occurred_at=T0, error_code="cancelled_unfilled", error_message="no liquidity inside the cap")
        assert o.state is OrderState.CANCELLED
        assert o.error_code == "cancelled_unfilled"
        assert o.error_message == "no liquidity inside the cap"

    def test_no_reason_leaves_the_error_fields_alone(self):
        o = _make_pending(order_type="limit", limit_price=Price(Decimal("100")))
        o.mark_submitted(exchange_order_id="ex-1", occurred_at=T0)
        o.mark_cancelled(occurred_at=T0)
        assert o.error_code is None and o.error_message is None
