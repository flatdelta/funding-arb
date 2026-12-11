"""OrderModel - persistence representation of the Order entity."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class OrderModel(Base):
    __tablename__ = "orders"

    # Identity
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    # Nullable FK-by-convention to positions.id - a stamp applied either
    # pre-submit (when the use case has already allocated the PositionId)
    # or post-finalize. We do not declare a real FK because:
    #   (a) orders may legitimately outlive position rows if we ever
    #       garbage-collect positions (future concern);
    #   (b) orders from abandoned opens never link to a Position at all.
    position_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)

    # Classification
    leg_role: Mapped[str] = mapped_column(String(32))
    exchange: Mapped[str] = mapped_column(String(32), index=True)
    symbol: Mapped[str] = mapped_column(String(64), index=True)
    side: Mapped[str] = mapped_column(String(8))  # "long" | "short"
    order_type: Mapped[str] = mapped_column(String(8))  # "market" | "limit"

    # Request parameters
    quantity: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    limit_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    # The mid the decision behind this order was priced against. Written at
    # order creation, never updated.
    reference_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)

    # State machine
    state: Mapped[str] = mapped_column(String(16), index=True)

    # Exchange echo / fill data
    exchange_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    fill_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    filled_quantity: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    fees_paid_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18), default=Decimal(0))
    # v8: provenance of the fees_paid_usd value. See FeeSource enum.
    fees_source: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")

    # Error trail (populated on REJECTED / UNKNOWN / FAILED)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Audit
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    __table_args__ = (
        # Reconciliation sweep: state + updated_at together is the query shape
        # of `list_pending_or_submitted_older_than`.
        Index("ix_orders_state_updated_at", "state", "updated_at"),
    )

    def __repr__(self) -> str:
        return f"<OrderModel id={self.id} symbol={self.symbol} state={self.state} role={self.leg_role}>"
