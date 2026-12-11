"""A UoW groups repository writes into a single atomic transaction and guarantees that domain events
produced inside it are dispatched only after a successful commit. If the transaction rolls back,
events are discarded.
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from bot.application.ports.order_fill_repository import OrderFillRepository
from bot.application.ports.order_repository import OrderRepository
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.trade_repository import TradeRepository


class UnitOfWork(Protocol):
    # Repositories are exposed as attributes so use cases reach them uniformly;
    # implementations provide transaction-scoped instances.
    positions: PositionRepository
    trades: TradeRepository
    orders: OrderRepository
    order_fills: OrderFillRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None:
        """Commit the transaction and dispatch accumulated domain events."""
        ...

    async def rollback(self) -> None:
        """Roll back; events produced in this UoW are discarded."""
        ...
