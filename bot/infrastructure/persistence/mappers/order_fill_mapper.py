"""OrderFillMapper - OrderFill entity <-> OrderFillModel."""

from __future__ import annotations

from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import OrderId
from bot.infrastructure.persistence.models.order_fill_model import OrderFillModel


def order_fill_to_model(fill: OrderFill) -> OrderFillModel:
    return OrderFillModel(
        id=fill.id.value,
        order_id=fill.order_id.value,
        price=fill.price,
        qty=fill.qty,
        fee_usd=fill.fee_usd,
        fee_currency=fill.fee_currency,
        is_maker=fill.is_maker,
        exchange_fill_id=fill.exchange_fill_id,
        filled_at=fill.filled_at,
        created_at=fill.created_at,
    )


def model_to_order_fill(model: OrderFillModel) -> OrderFill:
    return OrderFill(
        id=OrderFillId(model.id),
        order_id=OrderId(model.order_id),
        price=model.price,
        qty=model.qty,
        fee_usd=model.fee_usd,
        fee_currency=model.fee_currency,
        is_maker=model.is_maker,
        exchange_fill_id=model.exchange_fill_id,
        filled_at=model.filled_at,
        created_at=model.created_at,
    )
