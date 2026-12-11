"""Supporting types for the Order entity."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from bot.domain.errors import InvalidSymbolError


# Identity


@dataclass(frozen=True, slots=True, order=True)
class OrderId:
    """Identity for an Order record."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise InvalidSymbolError("order id must be non-empty")
        object.__setattr__(self, "value", self.value.strip().lower())

    @classmethod
    def generate(cls) -> OrderId:
        """Fresh UUID4-based identity. Used as client_order_id on the exchange."""
        return cls(str(uuid.uuid4()))

    def __str__(self) -> str:  # pragma: no cover - debug repr
        return self.value


# Lifecycle state machine


class OrderState(StrEnum):
    """Lifecycle of a single order attempt."""

    PENDING = "pending"
    SUBMITTED = "submitted"
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
    FAILED = "failed"


TERMINAL_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.PARTIAL,
        OrderState.REJECTED,
        OrderState.CANCELLED,
        OrderState.FAILED,
    }
)


# Role of an order in the trade lifecycle


class LegRole(StrEnum):
    """What this order is doing in the trade lifecycle."""

    OPEN_LONG = "open_long"
    OPEN_SHORT = "open_short"
    CLOSE_LONG = "close_long"
    CLOSE_SHORT = "close_short"
    ROLLBACK_LONG = "rollback_long"
    ROLLBACK_SHORT = "rollback_short"


# Fee source provenance


class FeeSource(StrEnum):
    """Where a recorded fee value came from."""

    UNKNOWN = "unknown"
    INLINE = "inline"
    EXCHANGE = "exchange"
    DEFAULT = "default"
