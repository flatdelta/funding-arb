"""TradeMapper - TradeRecord (domain/application) <-> TradeModel."""

from __future__ import annotations

from datetime import UTC, datetime

from bot.application.ports.trade_repository import TradeRecord
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.persistence.models.trade_model import TradeModel


def trade_to_model(trade: TradeRecord, *, now: datetime) -> TradeModel:
    return TradeModel(
        position_id=trade.position_id.value,
        symbol=trade.symbol.value,
        long_exchange=trade.long_exchange.name,
        short_exchange=trade.short_exchange.name,
        opened_at=_utc(trade.opened_at),
        closed_at=_utc(trade.closed_at),
        long_entry_price=trade.long_entry_price.value,
        long_exit_price=trade.long_exit_price.value,
        short_entry_price=trade.short_entry_price.value,
        short_exit_price=trade.short_exit_price.value,
        quantity=trade.quantity.abs,
        funding_received_usd=trade.funding_received.amount,
        realized_pnl_usd=trade.realized_pnl.amount,
        total_fees_usd=trade.total_fees.amount,
        close_reason=trade.close_reason.value,
        close_branch=trade.close_branch,
        created_at=_utc(now),
    )


def model_to_trade(model: TradeModel) -> TradeRecord:
    return TradeRecord(
        position_id=PositionId(model.position_id),
        symbol=Symbol(model.symbol),
        long_exchange=Exchange(model.long_exchange),
        short_exchange=Exchange(model.short_exchange),
        opened_at=_utc(model.opened_at),
        closed_at=_utc(model.closed_at),
        long_entry_price=Price(model.long_entry_price),
        long_exit_price=Price(model.long_exit_price),
        short_entry_price=Price(model.short_entry_price),
        short_exit_price=Price(model.short_exit_price),
        quantity=Quantity(model.quantity),
        funding_received=Money(model.funding_received_usd),
        realized_pnl=Money(model.realized_pnl_usd),
        total_fees=Money(model.total_fees_usd),
        close_reason=ExitReason(model.close_reason),
        close_branch=model.close_branch,
    )


def _utc(dt: datetime | None) -> datetime:
    if dt is None:  # pragma: no cover - DB rows always carry the timestamp
        return datetime.now(tz=UTC)
    if dt.tzinfo is None:  # pragma: no cover - SQLite legacy; Postgres returns aware
        return dt.replace(tzinfo=UTC)
    return dt
