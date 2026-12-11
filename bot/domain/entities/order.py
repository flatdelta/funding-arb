"""Order - persistence-side record of a single order attempt."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from bot.domain.entities.order_types import (
    TERMINAL_ORDER_STATES,
    FeeSource,
    LegRole,
    OrderId,
    OrderState,
)
from bot.domain.entities.position_types import PositionId
from bot.domain.errors import InvalidPositionTransitionError
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


# Order type is a str to keep this module independent of the DTO layer. We only
# need "market" / "limit" here; the DTO's OrderType enum validates at the
# use-case boundary.
OrderType = str  # "market" | "limit"


class Order:
    """Order entity. Mutable state machine, identity-based equality."""

    __slots__ = (
        "_client_order_id",
        "_created_at",
        "_error_code",
        "_error_message",
        "_exchange",
        "_exchange_order_id",
        "_fees_paid",
        "_fees_source",
        "_fill_price",
        "_filled_at",
        "_filled_quantity",
        "_id",
        "_leg_role",
        "_limit_price",
        "_order_type",
        "_position_id",
        "_quantity",
        "_reference_price",
        "_side",
        "_state",
        "_submitted_at",
        "_symbol",
        "_updated_at",
    )

    def __init__(
        self,
        *,
        id: OrderId,
        client_order_id: str,
        position_id: PositionId | None,
        leg_role: LegRole,
        exchange: Exchange,
        symbol: Symbol,
        side: Side,
        order_type: OrderType,
        quantity: Quantity,
        limit_price: Price | None,
        state: OrderState,
        created_at: datetime,
        reference_price: Price | None = None,
    ) -> None:
        self._id = id
        self._client_order_id = client_order_id
        self._position_id = position_id
        self._leg_role = leg_role
        self._exchange = exchange
        self._symbol = symbol
        self._side = side
        self._order_type = order_type
        self._quantity = quantity
        self._limit_price = limit_price
        self._reference_price = reference_price
        self._state = state
        self._created_at = created_at
        self._updated_at = created_at

        self._exchange_order_id: str | None = None
        self._fill_price: Price | None = None
        self._filled_quantity: Quantity | None = None
        self._fees_paid: Money = Money.zero()
        self._fees_source: FeeSource = FeeSource.UNKNOWN
        self._error_code: str | None = None
        self._error_message: str | None = None
        self._submitted_at: datetime | None = None
        self._filled_at: datetime | None = None

    # Factory

    @classmethod
    def new_pending(
        cls,
        *,
        leg_role: LegRole,
        exchange: Exchange,
        symbol: Symbol,
        side: Side,
        order_type: OrderType,
        quantity: Quantity,
        limit_price: Price | None,
        position_id: PositionId | None,
        created_at: datetime,
        id: OrderId | None = None,
        client_order_id: str | None = None,
        reference_price: Price | None = None,
    ) -> Order:
        """Create a brand-new PENDING order."""
        order_id = id if id is not None else OrderId.generate()
        coid = client_order_id if client_order_id is not None else order_id.value
        return cls(
            id=order_id,
            client_order_id=coid,
            position_id=position_id,
            leg_role=leg_role,
            exchange=exchange,
            symbol=symbol,
            side=side,
            order_type=order_type,
            quantity=quantity,
            limit_price=limit_price,
            state=OrderState.PENDING,
            created_at=created_at,
            reference_price=reference_price,
        )

    # Read-only accessors

    @property
    def id(self) -> OrderId:
        return self._id

    @property
    def client_order_id(self) -> str:
        return self._client_order_id

    @property
    def position_id(self) -> PositionId | None:
        return self._position_id

    @property
    def leg_role(self) -> LegRole:
        return self._leg_role

    @property
    def exchange(self) -> Exchange:
        return self._exchange

    @property
    def symbol(self) -> Symbol:
        return self._symbol

    @property
    def side(self) -> Side:
        return self._side

    @property
    def order_type(self) -> OrderType:
        return self._order_type

    @property
    def quantity(self) -> Quantity:
        return self._quantity

    @property
    def limit_price(self) -> Price | None:
        return self._limit_price

    @property
    def reference_price(self) -> Price | None:
        """The mid this order's decision was priced against, if known."""
        return self._reference_price

    @property
    def state(self) -> OrderState:
        return self._state

    @property
    def exchange_order_id(self) -> str | None:
        return self._exchange_order_id

    @property
    def fill_price(self) -> Price | None:
        return self._fill_price

    @property
    def filled_quantity(self) -> Quantity | None:
        return self._filled_quantity

    @property
    def fees_paid(self) -> Money:
        return self._fees_paid

    @property
    def fees_source(self) -> FeeSource:
        """Provenance of the recorded fees value. See FeeSource docstring."""
        return self._fees_source

    @property
    def error_code(self) -> str | None:
        return self._error_code

    @property
    def error_message(self) -> str | None:
        return self._error_message

    @property
    def created_at(self) -> datetime:
        return self._created_at

    @property
    def submitted_at(self) -> datetime | None:
        return self._submitted_at

    @property
    def filled_at(self) -> datetime | None:
        return self._filled_at

    @property
    def updated_at(self) -> datetime:
        return self._updated_at

    @property
    def is_terminal(self) -> bool:
        return self._state in TERMINAL_ORDER_STATES

    # State transitions

    def attach_position(self, position_id: PositionId) -> None:
        """Stamp a Position id onto an order after Position creation."""
        self._position_id = position_id

    def mark_submitted(
        self,
        *,
        exchange_order_id: str,
        occurred_at: datetime,
    ) -> None:
        """Called once the exchange has acknowledged receipt of the order (for market orders this is
        often coincident with mark_filled; gateways may skip SUBMITTED and go straight to FILLED
        when CCXT returns a filled order synchronously).
        """
        if self._state is not OrderState.PENDING:
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_submitted",
            )
        self._state = OrderState.SUBMITTED
        self._exchange_order_id = exchange_order_id
        self._submitted_at = occurred_at
        self._updated_at = occurred_at

    def mark_filled(
        self,
        *,
        exchange_order_id: str,
        fill_price: Price,
        filled_quantity: Quantity,
        fees_paid: Money,
        occurred_at: datetime,
        fees_source: FeeSource = FeeSource.UNKNOWN,
    ) -> None:
        """PENDING / SUBMITTED / UNKNOWN -> FILLED."""
        if self._state not in (OrderState.PENDING, OrderState.SUBMITTED, OrderState.UNKNOWN):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_filled",
            )
        if fees_source is FeeSource.EXCHANGE:
            # Reconciler sets EXCHANGE via apply_reconciled_fees, not via
            # mark_filled - keeps the responsibility split clean.
            raise ValueError(
                "FeeSource.EXCHANGE is reserved for apply_reconciled_fees; use INLINE or DEFAULT in mark_filled"
            )
        self._state = OrderState.FILLED
        self._exchange_order_id = exchange_order_id
        self._fill_price = fill_price
        self._filled_quantity = filled_quantity
        self._fees_paid = fees_paid
        # If caller didn't specify a source but recorded fees, infer INLINE
        # (came from place_order response). Zero fees with UNKNOWN means "to be
        # reconciled".
        if fees_source is FeeSource.UNKNOWN and fees_paid.amount > 0:
            self._fees_source = FeeSource.INLINE
        else:
            self._fees_source = fees_source
        if self._submitted_at is None:
            self._submitted_at = occurred_at
        self._filled_at = occurred_at
        self._updated_at = occurred_at

    def mark_partial(
        self,
        *,
        exchange_order_id: str,
        fill_price: Price,
        filled_quantity: Quantity,
        fees_paid: Money,
        occurred_at: datetime,
        fees_source: FeeSource = FeeSource.UNKNOWN,
    ) -> None:
        """SUBMITTED -> PARTIAL. Partial fill where the remainder is not coming."""
        if self._state not in (OrderState.SUBMITTED, OrderState.UNKNOWN):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_partial",
            )
        if fees_source is FeeSource.EXCHANGE:  # pragma: no cover - invariant guard, callers always pass INLINE/DEFAULT
            raise ValueError(
                "FeeSource.EXCHANGE is reserved for apply_reconciled_fees; use INLINE or DEFAULT in mark_partial"
            )
        self._state = OrderState.PARTIAL
        self._exchange_order_id = exchange_order_id
        self._fill_price = fill_price
        self._filled_quantity = filled_quantity
        self._fees_paid = fees_paid
        if fees_source is FeeSource.UNKNOWN and fees_paid.amount > 0:
            self._fees_source = FeeSource.INLINE
        else:
            self._fees_source = fees_source
        self._filled_at = occurred_at
        self._updated_at = occurred_at

    def apply_reconciled_fees(
        self,
        *,
        fees_paid: Money,
        source: FeeSource,
        occurred_at: datetime,
    ) -> bool:
        """Update fee data from post-fill reconciliation."""
        if self._state not in (OrderState.FILLED, OrderState.PARTIAL):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="apply_reconciled_fees",
            )
        if source not in (FeeSource.EXCHANGE, FeeSource.DEFAULT):
            raise ValueError(f"apply_reconciled_fees only accepts EXCHANGE or DEFAULT, got {source}")
        # Provenance ordering: EXCHANGE(nonzero) > INLINE(nonzero) > DEFAULT > UNKNOWN
        if self._fees_source is FeeSource.EXCHANGE and self._fees_paid.amount > 0:
            return False
        if self._fees_source is source and self._fees_paid.amount == fees_paid.amount:
            return False
        if self._fees_source is FeeSource.INLINE and self._fees_paid.amount > 0 and source is FeeSource.DEFAULT:
            # We already have a meaningful inline value; a default estimate would not
            # improve it. INLINE-zero is treated as no information and is overwritten
            # by DEFAULT (or EXCHANGE) - see provenance docstring.
            return False
        self._fees_paid = fees_paid
        self._fees_source = source
        self._updated_at = occurred_at
        return True

    def apply_reconciled_filled_quantity(
        self,
        *,
        filled_quantity: Quantity,
        occurred_at: datetime,
    ) -> bool:
        """Update aggregate filled_quantity from per-fill reconciliation."""
        if self._state not in (OrderState.FILLED, OrderState.PARTIAL):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="apply_reconciled_filled_quantity",
            )
        current = self._filled_quantity.value if self._filled_quantity is not None else Decimal(0)
        if filled_quantity.value <= current:
            return False
        self._filled_quantity = filled_quantity
        self._updated_at = occurred_at
        return True

    def mark_rejected(
        self,
        *,
        error_code: str | None,
        error_message: str | None,
        occurred_at: datetime,
    ) -> None:
        """PENDING / SUBMITTED / UNKNOWN -> REJECTED."""
        if self._state not in (OrderState.PENDING, OrderState.SUBMITTED, OrderState.UNKNOWN):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_rejected",
            )
        self._state = OrderState.REJECTED
        self._error_code = error_code
        self._error_message = error_message
        self._updated_at = occurred_at

    def mark_cancelled(
        self,
        *,
        occurred_at: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """SUBMITTED -> CANCELLED. Only meaningful for limit orders."""
        if self._state not in (OrderState.SUBMITTED, OrderState.UNKNOWN):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_cancelled",
            )
        self._state = OrderState.CANCELLED
        if error_code is not None or error_message is not None:
            self._error_code = error_code
            self._error_message = error_message
        self._updated_at = occurred_at

    def mark_unknown(
        self,
        *,
        error_code: str | None,
        error_message: str | None,
        occurred_at: datetime,
    ) -> None:
        """PENDING / SUBMITTED -> UNKNOWN."""
        if self._state not in (OrderState.PENDING, OrderState.SUBMITTED):
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_unknown",
            )
        self._state = OrderState.UNKNOWN
        self._error_code = error_code
        self._error_message = error_message
        self._updated_at = occurred_at

    def mark_failed(
        self,
        *,
        error_code: str | None,
        error_message: str | None,
        occurred_at: datetime,
    ) -> None:
        """Reconciliation exhausted retries; we're giving up on ever learning the true outcome."""
        if self._state is not OrderState.UNKNOWN:
            raise InvalidPositionTransitionError(
                current=self._state.value,
                requested="mark_failed",
            )
        self._state = OrderState.FAILED
        self._error_code = error_code
        self._error_message = error_message
        self._updated_at = occurred_at

    # Identity-based equality

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Order):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return self._id == other._id

    def __hash__(self) -> int:
        return hash(self._id)

    def __repr__(self) -> str:  # pragma: no cover - debug repr
        return (
            f"Order(id={self._id}, client_order_id={self._client_order_id}, "
            f"role={self._leg_role.value}, symbol={self._symbol}, "
            f"exchange={self._exchange}, state={self._state.value})"
        )
