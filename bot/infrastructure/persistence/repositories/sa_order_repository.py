"""Implements bot.application.ports.OrderRepository against the `orders` table. Unlike
SqlAlchemyPositionRepository there is no aggregate tracker: Orders do not emit domain events, so the
UnitOfWork has nothing to pull at commit.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import OrderId, OrderState
from bot.domain.entities.position_types import PositionId
from bot.infrastructure.persistence.mappers.order_mapper import (
    model_to_order,
    order_to_model,
)
from bot.infrastructure.persistence.models.order_model import OrderModel


class SqlAlchemyOrderRepository:
    """Implements OrderRepository Protocol over an AsyncSession."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    # Protocol - OrderRepository

    async def get(self, order_id: OrderId) -> Order | None:
        model = await self._s.get(OrderModel, order_id.value)
        if model is None:
            return None
        return model_to_order(model)

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        stmt = select(OrderModel).where(OrderModel.client_order_id == client_order_id)
        model = await self._s.scalar(stmt)
        if model is None:
            return None
        return model_to_order(model)

    async def save(self, order: Order) -> None:
        new_model = order_to_model(order)
        await self._s.merge(new_model)

    async def list_by_position(self, position_id: PositionId) -> Sequence[Order]:
        stmt = (
            select(OrderModel).where(OrderModel.position_id == position_id.value).order_by(OrderModel.created_at.asc())
        )
        result = await self._s.scalars(stmt)
        return [model_to_order(m) for m in result.all()]

    async def list_by_state(self, state: OrderState) -> Sequence[Order]:
        stmt = select(OrderModel).where(OrderModel.state == state.value)
        result = await self._s.scalars(stmt)
        return [model_to_order(m) for m in result.all()]

    async def list_pending_or_submitted_older_than(
        self,
        *,
        cutoff: datetime,
    ) -> Sequence[Order]:
        stmt = (
            select(OrderModel)
            .where(
                OrderModel.state.in_([OrderState.PENDING.value, OrderState.SUBMITTED.value]),
                OrderModel.updated_at < cutoff,
            )
            .order_by(OrderModel.updated_at.asc())
        )
        result = await self._s.scalars(stmt)
        return [model_to_order(m) for m in result.all()]

    async def list_unknown(self) -> Sequence[Order]:
        return await self.list_by_state(OrderState.UNKNOWN)

    async def list_filled_since(self, *, since: datetime) -> Sequence[Order]:
        stmt = (
            select(OrderModel)
            .where(
                OrderModel.state.in_([OrderState.FILLED.value, OrderState.PARTIAL.value]),
                OrderModel.filled_at >= since,
            )
            .order_by(OrderModel.filled_at.asc())
        )
        result = await self._s.scalars(stmt)
        return [model_to_order(m) for m in result.all()]
