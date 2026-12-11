"""PositionMapper - converts between the Position aggregate and PositionModel."""

from __future__ import annotations

from datetime import UTC, datetime

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import (
    ExitReason,
    PositionId,
    PositionState,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.infrastructure.persistence.models.position_model import PositionModel


def position_to_model(position: Position, *, now: datetime, created_at: datetime | None = None) -> PositionModel:
    """Build a PositionModel from a Position aggregate."""
    long_leg = position.long_leg
    short_leg = position.short_leg

    return PositionModel(
        id=position.id.value,
        symbol=position.symbol.value,
        long_exchange=position.pair.long_exchange.name,
        short_exchange=position.pair.short_exchange.name,
        dex_side_kind=(position.pair.dex_side.value if position.pair.dex_side is not None else None),
        state=position.state.value,
        opened_at=_ensure_utc(position.opened_at),
        closed_at=_ensure_utc(position.closed_at),
        long_leg_exchange=long_leg.exchange if long_leg else None,
        long_leg_quantity=long_leg.quantity.value if long_leg else None,
        long_leg_price=long_leg.price.value if long_leg else None,
        long_leg_exchange_order_id=long_leg.exchange_order_id if long_leg else None,
        long_leg_reference_price=(long_leg.reference_price.value if long_leg and long_leg.reference_price else None),
        long_leg_leverage=long_leg.leverage if long_leg else None,
        short_leg_exchange=short_leg.exchange if short_leg else None,
        short_leg_quantity=short_leg.quantity.value if short_leg else None,
        short_leg_price=short_leg.price.value if short_leg else None,
        short_leg_exchange_order_id=short_leg.exchange_order_id if short_leg else None,
        short_leg_reference_price=(
            short_leg.reference_price.value if short_leg and short_leg.reference_price else None
        ),
        short_leg_leverage=short_leg.leverage if short_leg else None,
        long_exit_price=_pos_attr(position, "_long_exit_price", "value"),
        short_exit_price=_pos_attr(position, "_short_exit_price", "value"),
        close_reason=(position.close_reason.value if position.close_reason else None),
        close_branch=position.close_branch,
        entry_slippage_fraction=_pos_attr(position, "_entry_slippage", "fraction"),
        funding_received_usd=position.funding_received.amount,
        fees_paid_usd=position.fees_paid.amount,
        last_basis_divergence_fraction=_pos_attr(position, "_last_basis_divergence", "fraction"),
        created_at=_ensure_utc(created_at) or _ensure_utc(now),
        updated_at=_ensure_utc(now),
    )


def model_to_position(model: PositionModel) -> Position:
    """Reconstruct a Position from its stored row."""
    pair = ExchangePair(
        long_exchange=Exchange(model.long_exchange),
        short_exchange=Exchange(model.short_exchange),
        dex_side=(ExchangeKind(model.dex_side_kind) if model.dex_side_kind is not None else None),
    )
    position = Position(
        id=PositionId(model.id),
        symbol=Symbol(model.symbol),
        pair=pair,
    )

    # Set internal state directly - __slots__ means plain attribute writes.
    position._state = PositionState(model.state)
    position._opened_at = _ensure_utc(model.opened_at)
    position._closed_at = _ensure_utc(model.closed_at)

    if (
        model.long_leg_exchange is not None
        and model.long_leg_quantity is not None
        and model.long_leg_price is not None
    ):
        position._long_leg = LegFill(
            exchange=model.long_leg_exchange,
            side=Side.LONG,
            quantity=Quantity(model.long_leg_quantity),
            price=Price(model.long_leg_price),
            exchange_order_id=model.long_leg_exchange_order_id,
            reference_price=(
                Price(model.long_leg_reference_price) if model.long_leg_reference_price is not None else None
            ),
            leverage=model.long_leg_leverage,
        )
    if (
        model.short_leg_exchange is not None
        and model.short_leg_quantity is not None
        and model.short_leg_price is not None
    ):
        position._short_leg = LegFill(
            exchange=model.short_leg_exchange,
            side=Side.SHORT,
            quantity=Quantity(model.short_leg_quantity),
            price=Price(model.short_leg_price),
            exchange_order_id=model.short_leg_exchange_order_id,
            reference_price=(
                Price(model.short_leg_reference_price) if model.short_leg_reference_price is not None else None
            ),
            leverage=model.short_leg_leverage,
        )

    if model.long_exit_price is not None:
        position._long_exit_price = Price(model.long_exit_price)
    if model.short_exit_price is not None:
        position._short_exit_price = Price(model.short_exit_price)
    if model.close_reason is not None:
        position._close_reason = ExitReason(model.close_reason)
    if model.close_branch is not None:
        position._close_branch = model.close_branch
    if model.entry_slippage_fraction is not None:
        position._entry_slippage = SlippagePct(model.entry_slippage_fraction)
    position._funding_received = Money(model.funding_received_usd)
    position._fees_paid = Money(model.fees_paid_usd)
    if model.last_basis_divergence_fraction is not None:  # pragma: no cover - set when divergence sample exists
        position._last_basis_divergence = SlippagePct(model.last_basis_divergence_fraction)
    # Reconstructed positions never carry pending events.
    position._events = []
    return position


# helpers


def _ensure_utc(dt: datetime | None) -> datetime | None:
    """Some DB drivers return naive datetimes; coerce to UTC-aware."""
    if dt is None:
        return None
    if dt.tzinfo is None:  # pragma: no cover - SQLite legacy; Postgres returns aware
        return dt.replace(tzinfo=UTC)
    return dt


def _pos_attr(position: Position, attr: str, sub: str) -> object:
    """Read a private VO attribute and pull out its scalar (`value`/`fraction`)."""
    v = getattr(position, attr, None)
    if v is None:
        return None
    return getattr(v, sub)
