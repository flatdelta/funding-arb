"""OrderFill - domain entity for one atomic fill slice of an Order."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.domain.entities.order_types import OrderId
from bot.domain.errors import InvalidSymbolError


@dataclass(frozen=True, slots=True, order=True)
class OrderFillId:
    """Identity for an OrderFill record. UUID4 generated client-side."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise InvalidSymbolError("order_fill id must be non-empty")

    @classmethod
    def new(cls) -> OrderFillId:
        return cls(str(uuid.uuid4()))


@dataclass(frozen=True, slots=True)
class OrderFill:
    """One fill slice of an Order."""

    id: OrderFillId
    order_id: OrderId
    price: Decimal
    qty: Decimal
    fee_usd: Decimal
    fee_currency: str
    is_maker: bool
    exchange_fill_id: str
    filled_at: datetime
    created_at: datetime = field(default_factory=lambda: datetime.now())

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError(f"OrderFill.qty must be positive (got {self.qty})")
        if self.price <= 0:
            raise ValueError(f"OrderFill.price must be positive (got {self.price})")
        if not self.exchange_fill_id:
            raise ValueError("OrderFill.exchange_fill_id must be non-empty")
        if self.filled_at.tzinfo is None:
            raise ValueError("OrderFill.filled_at must be timezone-aware")
        if self.created_at.tzinfo is None:
            raise ValueError("OrderFill.created_at must be timezone-aware")
