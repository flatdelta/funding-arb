"""SQLAlchemy rows for the TransferLedger."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


_AMOUNT = Numeric(38, 18)


class TransferRow(Base):
    __tablename__ = "treasury_transfers"

    transfer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    source_venue: Mapped[str] = mapped_column(String(32))
    dest_venue: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(16))
    # 5b: dst_currency differs from currency only on chained SWAP hops
    # (USDT->USDC). Defaults to currency in the migration.
    dst_currency: Mapped[str] = mapped_column(String(16))
    rail_kind: Mapped[str] = mapped_column(String(16), default="withdraw")
    amount: Mapped[Decimal] = mapped_column(_AMOUNT)
    state: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(String(64))
    # 5b: chain support. `predecessor_transfer_id` blocks dispatch until the
    # predecessor reaches SETTLED.
    predecessor_transfer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chain_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rail_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    observed_amount: Mapped[Decimal | None] = mapped_column(_AMOUNT, nullable=True)
    fee: Mapped[Decimal | None] = mapped_column(_AMOUNT, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Reservation guard reads SUM(amount) where source_venue, currency,
    # state='reserved' - index it. Chain continuation reads where
    # predecessor_transfer_id = X - index it so each kind=confirmed event fires
    # a fast lookup.
    __table_args__ = (
        Index("ix_treasury_transfers_reservation", "source_venue", "currency", "state"),
        Index(
            "ix_treasury_transfers_predecessor",
            "predecessor_transfer_id",
            postgresql_where="predecessor_transfer_id IS NOT NULL",
        ),
        # 5b.10: chain reaper sweeps RESERVED chained transfers by age.
        # Partial-index the RESERVED + chained subset so the reaper's
        # `created_at < cutoff` scan stays index-only.
        Index(
            "ix_treasury_transfers_stuck_chained",
            "created_at",
            postgresql_where="state = 'reserved' AND predecessor_transfer_id IS NOT NULL",
        ),
    )


class TransferEventRow(Base):
    __tablename__ = "treasury_transfer_events"

    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    transfer_id: Mapped[str] = mapped_column(String(64), ForeignKey("treasury_transfers.transfer_id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(48))
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict] = mapped_column(JSONB)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (UniqueConstraint("transfer_id", "seq", name="uq_transfer_event_seq"),)
