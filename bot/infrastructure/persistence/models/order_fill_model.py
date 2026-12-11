"""OrderFillModel - SQLAlchemy mapping for the `order_fills` table."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class OrderFillModel(Base):
    __tablename__ = "order_fills"

    # Identity
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # FK to the parent order. Cascade on delete keeps the table in sync if an
    # order row is ever garbage-collected; in practice orders outlive fills, so
    # this is defensive.
    order_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("orders.id", ondelete="CASCADE"),
        index=True,
    )

    # Fill data
    price: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    qty: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    # SIGNED - maker rebates (e.g. Aster) come through as negative.
    fee_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    fee_currency: Mapped[str] = mapped_column(String(16))
    is_maker: Mapped[bool] = mapped_column(Boolean)
    exchange_fill_id: Mapped[str] = mapped_column(String(128))

    # Audit
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # Idempotency on (order_id, exchange_fill_id). Retrying record_fill
        # after a transient failure won't insert duplicates.
        UniqueConstraint("order_id", "exchange_fill_id", name="uq_order_fills_order_id_exchange_fill_id"),
        # Composite for `fetch_fills_for_order` ordered query.
        Index("ix_order_fills_order_id_filled_at", "order_id", "filled_at"),
    )

    def __repr__(self) -> str:
        return f"<OrderFillModel id={self.id} order_id={self.order_id} qty={self.qty} is_maker={self.is_maker}>"
