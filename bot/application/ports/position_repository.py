"""Aggregate-root repository for Position. Only the Position aggregate is stored/loaded here - related
entities (LegFill) travel with their parent as part of the aggregate boundary.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Symbol


class PositionRepository(Protocol):
    async def get(self, position_id: PositionId) -> Position | None:
        """Load a position by id. Returns None if not found."""
        ...

    async def save(self, position: Position) -> None:
        """Persist a position (insert or update). Does not commit - commit is UnitOfWork's
        responsibility.
        """
        ...

    async def list_by_state(self, state: PositionState) -> Sequence[Position]:
        """All positions currently in the given state."""
        ...

    async def list_open(self) -> Sequence[Position]:
        """Convenience: all OPEN positions."""
        ...

    async def refresh_funding_from_ledger(self, position_id: PositionId) -> Money:
        """Recompute the position's funding total from the funding ledger."""
        ...

    async def add_fees(self, position_id: PositionId, delta: Money) -> None:
        """Add to the position's fee total atomically."""
        ...

    async def refresh_fees_from_orders(self, position_id: PositionId) -> Money:
        """Recompute the fee total from the orders that belong to it."""
        ...

    async def exists_open_for_symbol(self, symbol: Symbol) -> bool:
        """True iff there is at least one OPEN position on `symbol`."""
        ...
