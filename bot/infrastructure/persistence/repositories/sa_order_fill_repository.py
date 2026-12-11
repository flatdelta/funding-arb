"""Implements bot.application.ports.OrderFillRepository against the `order_fills` table. Mirrors the
established Sql repository pattern (merge for upsert / explicit select for reads).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from bot.application.ports.order_fill_repository import MakerExecutionStats
from bot.domain.entities.order_fill import OrderFill
from bot.domain.entities.order_types import OrderId
from bot.infrastructure.persistence.mappers.order_fill_mapper import (
    model_to_order_fill,
    order_fill_to_model,
)
from bot.infrastructure.persistence.models.order_fill_model import OrderFillModel


class SqlAlchemyOrderFillRepository:
    """Implements OrderFillRepository Protocol over an AsyncSession."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    # Protocol - OrderFillRepository

    async def record_fill(self, fill: OrderFill) -> None:
        """Insert one fill slice. Idempotent on (order_id, exchange_fill_id)."""
        model = order_fill_to_model(fill)
        stmt = pg_insert(OrderFillModel).values(
            id=model.id,
            order_id=model.order_id,
            price=model.price,
            qty=model.qty,
            fee_usd=model.fee_usd,
            fee_currency=model.fee_currency,
            is_maker=model.is_maker,
            exchange_fill_id=model.exchange_fill_id,
            filled_at=model.filled_at,
            created_at=model.created_at,
        )
        stmt = stmt.on_conflict_do_nothing(
            constraint="uq_order_fills_order_id_exchange_fill_id",
        )
        await self._s.execute(stmt)

    async def fetch_fills_for_order(self, order_id: OrderId) -> Sequence[OrderFill]:
        stmt = (
            select(OrderFillModel)
            .where(OrderFillModel.order_id == order_id.value)
            .order_by(OrderFillModel.filled_at.asc())
        )
        result = await self._s.scalars(stmt)
        return [model_to_order_fill(m) for m in result.all()]

    async def total_filled_quantity(self, order_id: OrderId) -> Decimal:
        stmt = select(func.coalesce(func.sum(OrderFillModel.qty), Decimal(0))).where(
            OrderFillModel.order_id == order_id.value
        )
        result = await self._s.scalar(stmt)
        return Decimal(result) if result is not None else Decimal(0)

    async def total_fees(self, order_id: OrderId) -> Decimal:
        stmt = select(func.coalesce(func.sum(OrderFillModel.fee_usd), Decimal(0))).where(
            OrderFillModel.order_id == order_id.value
        )
        result = await self._s.scalar(stmt)
        return Decimal(result) if result is not None else Decimal(0)

    async def maker_taker_breakdown(self, order_id: OrderId) -> tuple[Decimal, Decimal]:
        # Two separate SUMs - one filtered for maker, one for taker. COALESCE
        # so an order with no fills returns (0, 0) not (None, None).
        maker_stmt = select(func.coalesce(func.sum(OrderFillModel.qty), Decimal(0))).where(
            OrderFillModel.order_id == order_id.value,
            OrderFillModel.is_maker.is_(True),
        )
        taker_stmt = select(func.coalesce(func.sum(OrderFillModel.qty), Decimal(0))).where(
            OrderFillModel.order_id == order_id.value,
            OrderFillModel.is_maker.is_(False),
        )
        maker = await self._s.scalar(maker_stmt)
        taker = await self._s.scalar(taker_stmt)
        return Decimal(maker or 0), Decimal(taker or 0)

    async def fills_in_window(self, *, start: datetime, end: datetime) -> Sequence[OrderFill]:
        stmt = (
            select(OrderFillModel)
            .where(
                OrderFillModel.filled_at >= start,
                OrderFillModel.filled_at < end,
            )
            .order_by(OrderFillModel.filled_at.asc())
        )
        result = await self._s.scalars(stmt)
        return [model_to_order_fill(m) for m in result.all()]

    async def maker_stats_since(self, since: datetime) -> MakerExecutionStats:
        # Single aggregate row - 5 expressions on the same rows:
        #   count(*), sum(qty where maker), sum(qty where taker),
        #   sum(fee where maker), sum(fee where taker).
        # COALESCE keeps the empty-window case as numeric zeros rather
        # than Nones leaking into the DTO.
        maker_qty_expr = func.coalesce(
            func.sum(OrderFillModel.qty).filter(OrderFillModel.is_maker.is_(True)),
            Decimal(0),
        )
        taker_qty_expr = func.coalesce(
            func.sum(OrderFillModel.qty).filter(OrderFillModel.is_maker.is_(False)),
            Decimal(0),
        )
        maker_fee_expr = func.coalesce(
            func.sum(OrderFillModel.fee_usd).filter(OrderFillModel.is_maker.is_(True)),
            Decimal(0),
        )
        taker_fee_expr = func.coalesce(
            func.sum(OrderFillModel.fee_usd).filter(OrderFillModel.is_maker.is_(False)),
            Decimal(0),
        )
        stmt = select(
            func.count(OrderFillModel.id),
            maker_qty_expr,
            taker_qty_expr,
            maker_fee_expr,
            taker_fee_expr,
        ).where(OrderFillModel.filled_at >= since)
        row = (await self._s.execute(stmt)).one()
        n, maker_qty, taker_qty, maker_fee, taker_fee = row
        return MakerExecutionStats(
            fills_count=int(n or 0),
            maker_qty=Decimal(maker_qty or 0),
            taker_qty=Decimal(taker_qty or 0),
            maker_fee_usd=Decimal(maker_fee or 0),
            taker_fee_usd=Decimal(taker_fee or 0),
        )
