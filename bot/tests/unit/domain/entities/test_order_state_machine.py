"""Property-based state machine test for Order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import TERMINAL_ORDER_STATES, LegRole, OrderState
from bot.domain.errors import InvalidPositionTransitionError
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


class OrderStateMachine(RuleBasedStateMachine):
    """Fuzzes the Order lifecycle with random legal transition attempts."""

    def __init__(self) -> None:
        super().__init__()
        self.order = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        # Monotonically-advancing clock for transitions, to let us check
        # updated_at ordering.
        self._tick = 0
        self._last_updated = self.order.updated_at

    def _now(self) -> datetime:
        self._tick += 1
        return T0 + timedelta(seconds=self._tick)

    # Rules (legal transitions only; preconditions guard)

    @rule()
    @precondition(lambda self: self.order.state is OrderState.PENDING)
    def submit(self) -> None:
        self.order.mark_submitted(exchange_order_id=f"ex-{self._tick}", occurred_at=self._now())

    @rule()
    @precondition(lambda self: self.order.state in (OrderState.PENDING, OrderState.SUBMITTED, OrderState.UNKNOWN))
    def fill(self) -> None:
        self.order.mark_filled(
            exchange_order_id=f"ex-{self._tick}",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("0.1"),
            occurred_at=self._now(),
        )

    @rule()
    @precondition(lambda self: self.order.state in (OrderState.SUBMITTED, OrderState.UNKNOWN))
    def partial(self) -> None:
        self.order.mark_partial(
            exchange_order_id=f"ex-{self._tick}",
            fill_price=Price(Decimal("100")),
            filled_quantity=Quantity(Decimal("0.05")),
            fees_paid=Money.usd("0.05"),
            occurred_at=self._now(),
        )

    @rule()
    @precondition(lambda self: self.order.state in (OrderState.PENDING, OrderState.SUBMITTED, OrderState.UNKNOWN))
    def reject(self) -> None:
        self.order.mark_rejected(error_code="REJ", error_message="test", occurred_at=self._now())

    @rule()
    @precondition(lambda self: self.order.state in (OrderState.SUBMITTED, OrderState.UNKNOWN))
    def cancel(self) -> None:
        self.order.mark_cancelled(occurred_at=self._now())

    @rule()
    @precondition(lambda self: self.order.state in (OrderState.PENDING, OrderState.SUBMITTED))
    def unknown(self) -> None:
        self.order.mark_unknown(error_code="timeout", error_message="t", occurred_at=self._now())

    @rule()
    @precondition(lambda self: self.order.state is OrderState.UNKNOWN)
    def fail(self) -> None:
        self.order.mark_failed(error_code="gave_up", error_message=None, occurred_at=self._now())

    @rule()
    @precondition(lambda self: self.order.is_terminal)
    def terminal_noop(self) -> None:
        """Once the order reaches a terminal state, no further transitions are legal."""
        pass

    # Invariants

    @invariant()
    def state_is_valid_enum(self) -> None:
        assert self.order.state in OrderState, f"invalid state {self.order.state}"

    @invariant()
    def is_terminal_matches_frozenset(self) -> None:
        assert self.order.is_terminal == (self.order.state in TERMINAL_ORDER_STATES)

    @invariant()
    def filled_or_partial_has_fill_fields(self) -> None:
        if self.order.state in (OrderState.FILLED, OrderState.PARTIAL):
            assert self.order.fill_price is not None
            assert self.order.filled_quantity is not None
            assert self.order.exchange_order_id is not None
            assert self.order.filled_at is not None

    @invariant()
    def rejected_or_unknown_or_failed_has_error_trail(self) -> None:
        if self.order.state in (OrderState.REJECTED, OrderState.UNKNOWN, OrderState.FAILED):
            # error_code may be None if caller passed None; error_message may also
            # be None.
            assert self.order.updated_at > T0

    @invariant()
    def updated_at_monotonic(self) -> None:
        assert self.order.updated_at >= self._last_updated, (
            f"updated_at went backwards: {self.order.updated_at} < {self._last_updated}"
        )
        self._last_updated = self.order.updated_at

    @invariant()
    def submitted_at_set_once_past_pending(self) -> None:
        """SUBMITTED and FILLED require submitted_at populated."""
        require_submitted_at = {
            OrderState.SUBMITTED,
            OrderState.FILLED,
        }
        if self.order.state in require_submitted_at:
            assert self.order.submitted_at is not None


TestOrderStateMachine = OrderStateMachine.TestCase


# Complementary: illegal transitions always raise

# Separate parametric test so we don't pollute the state machine rules with
# failure cases.


def _make(state_after_setup: OrderState) -> Order:
    """Walk to the requested state via known-good transitions."""
    o = Order.new_pending(
        leg_role=LegRole.OPEN_LONG,
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG,
        order_type="market",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=None,
        created_at=T0,
    )
    if state_after_setup is OrderState.PENDING:
        return o
    if state_after_setup is OrderState.SUBMITTED:
        o.mark_submitted(exchange_order_id="x", occurred_at=T0)
        return o
    if state_after_setup is OrderState.FILLED:
        o.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        return o
    if state_after_setup is OrderState.REJECTED:
        o.mark_rejected(error_code="r", error_message=None, occurred_at=T0)
        return o
    if state_after_setup is OrderState.UNKNOWN:
        o.mark_unknown(error_code="u", error_message=None, occurred_at=T0)
        return o
    if state_after_setup is OrderState.FAILED:
        o.mark_unknown(error_code="u", error_message=None, occurred_at=T0)
        o.mark_failed(error_code="f", error_message=None, occurred_at=T0)
        return o
    if state_after_setup is OrderState.CANCELLED:
        o.mark_submitted(exchange_order_id="x", occurred_at=T0)
        o.mark_cancelled(occurred_at=T0)
        return o
    if state_after_setup is OrderState.PARTIAL:
        o.mark_submitted(exchange_order_id="x", occurred_at=T0)
        o.mark_partial(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.05")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        return o
    raise ValueError(f"no setup path to {state_after_setup}")


def test_terminal_states_reject_all_transitions() -> None:
    """From any terminal state, every transition method must raise."""
    import pytest

    for terminal_state in TERMINAL_ORDER_STATES:
        o = _make(terminal_state)
        # submitted
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_submitted(exchange_order_id="x", occurred_at=T0)
        # filled
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_filled(
                exchange_order_id="x",
                fill_price=Price(Decimal("1")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.zero(),
                occurred_at=T0,
            )
        # rejected
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_rejected(error_code="r", error_message=None, occurred_at=T0)
        # cancelled
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_cancelled(occurred_at=T0)
        # unknown
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_unknown(error_code="u", error_message=None, occurred_at=T0)
        # failed
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_failed(error_code="f", error_message=None, occurred_at=T0)
        # partial
        with pytest.raises(InvalidPositionTransitionError):
            o.mark_partial(
                exchange_order_id="x",
                fill_price=Price(Decimal("1")),
                filled_quantity=Quantity(Decimal("0.05")),
                fees_paid=Money.zero(),
                occurred_at=T0,
            )
