"""OrderFillRepository - Protocol for persisting / querying per-fill records."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from bot.domain.entities.order_fill import OrderFill
from bot.domain.entities.order_types import OrderId


@dataclass(frozen=True, slots=True)
class MakerExecutionStats:
    fills_count: int
    maker_qty: Decimal
    taker_qty: Decimal
    maker_fee_usd: Decimal
    taker_fee_usd: Decimal

    @property
    def total_qty(self) -> Decimal:
        return self.maker_qty + self.taker_qty

    @property
    def capture_rate(self) -> Decimal:
        """maker_qty / total_qty, or Decimal(0) when no fills."""
        if self.total_qty <= 0:
            return Decimal(0)
        return self.maker_qty / self.total_qty


class OrderFillRepository(Protocol):
    async def record_fill(self, fill: OrderFill) -> None:
        """Persist one fill slice. Idempotent on (order_id, exchange_fill_id)."""
        ...

    async def fetch_fills_for_order(self, order_id: OrderId) -> Sequence[OrderFill]:
        """All fills for an order, ordered by filled_at ASC."""
        ...

    async def total_filled_quantity(self, order_id: OrderId) -> Decimal:
        """Sum of fill qty for an order. Returns Decimal(0) when no fills."""
        ...

    async def total_fees(self, order_id: OrderId) -> Decimal:
        """Sum of fee_usd for an order, SIGNED (rebates are negative)."""
        ...

    async def maker_taker_breakdown(self, order_id: OrderId) -> tuple[Decimal, Decimal]:
        """Returns (maker_qty, taker_qty) sums for the order."""
        ...

    async def fills_in_window(self, *, start: datetime, end: datetime) -> Sequence[OrderFill]:
        """All fills with filled_at in [start, end), ordered by filled_at ASC."""
        ...

    async def maker_stats_since(self, since: datetime) -> MakerExecutionStats:
        """Aggregate maker/taker stats for fills with filled_at >= since."""
        ...
