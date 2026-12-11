"""Order request / result / snapshot DTOs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class OrderTimeInForce(StrEnum):
    """Time-in-force for limit orders."""

    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"


class OrderRejectReason(StrEnum):
    """Why an order was rejected at place time."""

    WOULD_CROSS = "would_cross"
    UNKNOWN = "unknown"


class OrderStatus(StrEnum):
    # Place-time outcomes (returned by place_order)
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    REJECTED = "rejected"
    FAILED = "failed"
    # Fetch-time states (returned by fetch_order / cancel_order)
    OPEN = "open"  # accepted, still resting on the book (no fills yet)
    CANCELLED = "cancelled"
    NOT_FOUND = "not_found"  # exchange has no record of the order


# Convenience sets for callers
TERMINAL_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.REJECTED,
        OrderStatus.FAILED,
        OrderStatus.CANCELLED,
        OrderStatus.NOT_FOUND,
    }
)


@dataclass(frozen=True, slots=True)
class OrderRequest:
    symbol: Symbol
    exchange: Exchange
    side: Side
    quantity: Quantity  # always positive; side encodes direction
    order_type: OrderType
    limit_price: Price | None = None  # required for LIMIT orders
    # Optional caller-controlled id. When set, the gateway passes it through to
    # the exchange so subsequent fetch_order / cancel_order can find it.
    client_order_id: str | None = None
    reduce_only: bool = False
    # Post-only limit. When True (only valid for LIMIT orders), the order is
    # rejected by the exchange if it would cross the spread - preserving the
    # maker-fee guarantee.
    post_only: bool = False
    # Time-in-force. Defaults to GTC.
    time_in_force: OrderTimeInForce = OrderTimeInForce.GTC

    def __post_init__(self) -> None:
        # post_only is meaningful only for LIMIT - guard against accidental
        # MARKET + post_only construction at the use-case boundary.
        if self.post_only and self.order_type is not OrderType.LIMIT:
            raise ValueError("post_only=True is only valid for LIMIT orders")
        # LIMIT orders require a price (existing constraint, now enforced).
        if self.order_type is OrderType.LIMIT and self.limit_price is None:
            raise ValueError("LIMIT orders require limit_price")

    @property
    def is_immediate(self) -> bool:
        """True when the order cannot rest on the book: MARKET, or a LIMIT with IOC/FOK time-in-force."""
        if self.order_type is OrderType.MARKET:
            return True
        return self.time_in_force in (OrderTimeInForce.IOC, OrderTimeInForce.FOK)


@dataclass(frozen=True, slots=True)
class OrderResult:
    """Outcome of a single place_order call."""

    request: OrderRequest
    status: OrderStatus
    fill_price: Price | None  # None if rejected/failed
    filled_quantity: Quantity  # always positive; may be < request.quantity
    fees_paid: Money
    exchange_order_id: str | None  # provider's id, if the order was accepted
    filled_at: datetime | None  # None if not filled
    # Structured reject classification (set only when status=REJECTED).
    reject_reason: OrderRejectReason | None = None
    # Venue's own rejection text (set only when status=REJECTED). Persisted
    # onto orders.error_message so forensics don't depend on log retention -
    # without it every reject reads "gateway returned status=rejected" while
    # the actual cause (lighter 21613, HL wallet-recovery mismatch, mexc
    # 6002) lives only in rotating gateway logs.
    reject_detail: str | None = None

    @property
    def is_filled(self) -> bool:
        return self.status is OrderStatus.FILLED

    @property
    def is_failed(self) -> bool:
        return self.status in (OrderStatus.REJECTED, OrderStatus.FAILED)


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    """Current state of an order as observed from the exchange."""

    client_order_id: str
    exchange_order_id: str | None
    exchange: Exchange
    symbol: Symbol
    status: OrderStatus
    fill_price: Price | None
    filled_quantity: Quantity  # always positive; 0 if nothing filled
    fees_paid: Money
    filled_at: datetime | None
    observed_at: datetime  # when we took this snapshot
    reason: str | None = None  # human-readable (e.g. "insufficient balance")

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_ORDER_STATUSES

    @property
    def is_filled(self) -> bool:
        return self.status is OrderStatus.FILLED

    @property
    def is_open(self) -> bool:
        return self.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


# Leverage configuration


@dataclass(frozen=True, slots=True)
class SetLeverageResult:
    """`requested` is what the caller asked for. `accepted` is what the exchange actually set - for
    one-way mode, this is the new leverage on (account, symbol).
    """

    requested: int
    accepted: int
    capped: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True iff the exchange confirmed some positive leverage."""
        return self.accepted > 0 and self.error is None
