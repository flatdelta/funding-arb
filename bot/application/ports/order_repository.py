"""Persists Order entities. Unlike PositionRepository - which manages a mutable aggregate with
event-emitting state transitions - OrderRepository is a plain CRUD store: `save` is
insert-or-update, `get` looks up by id, and a few query methods support reconciliation workflows.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import OrderId, OrderState
from bot.domain.entities.position_types import PositionId


class OrderRepository(Protocol):
    async def get(self, order_id: OrderId) -> Order | None:
        """Load an order by internal id. Returns None if not found."""
        ...

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        """Load by client_order_id. Used on reconciliation to look up an attempt."""
        ...

    async def save(self, order: Order) -> None:
        """Insert or update the order. Does not commit - that's UnitOfWork's job."""
        ...

    async def list_by_position(self, position_id: PositionId) -> Sequence[Order]:
        """All orders linked to a given position, ordered by created_at asc."""
        ...

    async def list_by_state(self, state: OrderState) -> Sequence[Order]:
        """All orders currently in the given state."""
        ...

    async def list_pending_or_submitted_older_than(
        self,
        *,
        cutoff: datetime,
    ) -> Sequence[Order]:
        """Orders in PENDING or SUBMITTED state whose updated_at is older than `cutoff`. Primary use:
        reconciliation sweep to resolve lost orders.
        """
        ...

    async def list_unknown(self) -> Sequence[Order]:
        """Orders in UNKNOWN state. Primary use: reconciliation targets."""
        ...

    async def list_filled_since(self, *, since: datetime) -> Sequence[Order]:
        """FILLED / PARTIAL orders with ``filled_at >= since``, any position."""
        ...
