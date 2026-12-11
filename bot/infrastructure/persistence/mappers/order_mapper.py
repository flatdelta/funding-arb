"""OrderMapper - Order entity <-> OrderModel."""

from __future__ import annotations

from datetime import UTC, datetime

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import FeeSource, LegRole, OrderId, OrderState
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.persistence.models.order_model import OrderModel


def order_to_model(order: Order) -> OrderModel:
    """Serialize an Order entity to its persistence row."""
    return OrderModel(
        id=order.id.value,
        client_order_id=order.client_order_id,
        position_id=order.position_id.value if order.position_id is not None else None,
        leg_role=order.leg_role.value,
        exchange=order.exchange.name,
        symbol=order.symbol.value,
        side=order.side.value,
        order_type=order.order_type,
        quantity=order.quantity.value,
        limit_price=order.limit_price.value if order.limit_price is not None else None,
        reference_price=(order.reference_price.value if order.reference_price is not None else None),
        state=order.state.value,
        exchange_order_id=order.exchange_order_id,
        fill_price=order.fill_price.value if order.fill_price is not None else None,
        filled_quantity=(order.filled_quantity.value if order.filled_quantity is not None else None),
        fees_paid_usd=order.fees_paid.amount,
        fees_source=order.fees_source.value,
        error_code=order.error_code,
        error_message=order.error_message,
        created_at=_utc(order.created_at),
        submitted_at=_ensure_utc(order.submitted_at),
        filled_at=_ensure_utc(order.filled_at),
        updated_at=_utc(order.updated_at),
    )


def model_to_order(model: OrderModel) -> Order:
    """Reconstruct an Order entity from its persistence row."""
    order = Order(
        id=OrderId(model.id),
        client_order_id=model.client_order_id,
        position_id=PositionId(model.position_id) if model.position_id is not None else None,
        leg_role=LegRole(model.leg_role),
        exchange=Exchange(model.exchange),
        symbol=Symbol(model.symbol),
        side=Side(model.side),
        order_type=model.order_type,
        quantity=Quantity(model.quantity),
        limit_price=Price(model.limit_price) if model.limit_price is not None else None,
        reference_price=(Price(model.reference_price) if model.reference_price is not None else None),
        state=OrderState(model.state),
        created_at=_utc(model.created_at),
    )

    # Restore post-creation fields via slot writes.
    order._exchange_order_id = model.exchange_order_id
    order._fill_price = Price(model.fill_price) if model.fill_price is not None else None
    order._filled_quantity = Quantity(model.filled_quantity) if model.filled_quantity is not None else None
    order._fees_paid = Money(model.fees_paid_usd)
    # Robust against legacy rows where `fees_source` is missing or holds a
    # value not in the enum (corrupted manual edit). Falls back to UNKNOWN -
    # which means "we don't know where this came from" - which is exactly true
    # for legacy rows.
    raw_source = getattr(model, "fees_source", None) or "unknown"
    try:
        order._fees_source = FeeSource(raw_source)
    except ValueError:  # pragma: no cover - legacy rows with corrupted fees_source
        order._fees_source = FeeSource.UNKNOWN
    order._error_code = model.error_code
    order._error_message = model.error_message
    order._submitted_at = _ensure_utc(model.submitted_at)
    order._filled_at = _ensure_utc(model.filled_at)
    order._updated_at = _utc(model.updated_at)

    return order


# helpers


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return _utc(dt)
