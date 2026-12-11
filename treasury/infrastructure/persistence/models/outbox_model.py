"""SQLAlchemy rows for the outbox transport (coordinator <-> executor)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


_AMOUNT = Numeric(38, 18)


class DispatchCommandRow(Base):
    __tablename__ = "treasury_dispatch_commands"

    command_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    transfer_id: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    source_venue: Mapped[str] = mapped_column(String(32))
    dest_venue: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(16))
    # Dst_currency differs from currency only on SWAP rails; backfill in
    # migration 0005 sets dst_currency = currency for legacy rows so the column
    # is NOT NULL.
    dst_currency: Mapped[str] = mapped_column(String(16))
    # Rail_kind is "withdraw" (default) or "swap" (Convert API).
    rail_kind: Mapped[str] = mapped_column(String(16), default="withdraw")
    amount: Mapped[Decimal] = mapped_column(_AMOUNT)
    status: Mapped[str] = mapped_column(String(16))
    rail_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # W3C trace-context header injected by the coordinator on write and
    # extracted by the executor's DispatchConsumer so the cross-process
    # dispatch hop is a single trace (migration 0008, hard review #6).
    traceparent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Earliest the executor may claim this row again. Set only when a venue
    # answered "not yet" - a fresh deposit still inside its confirmation hold -
    # so the retry paces itself instead of hammering the venue every poll_sec.
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_treasury_dispatch_idempotency_key"),
        Index("ix_treasury_dispatch_pending", "status", "created_at"),
    )


class RailEventRow(Base):
    __tablename__ = "treasury_rail_events"

    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    transfer_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    rail_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    observed_amount: Mapped[Decimal | None] = mapped_column(_AMOUNT, nullable=True)
    fee: Mapped[Decimal | None] = mapped_column(_AMOUNT, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # W3C trace-context stamped by the row's producer (dispatch span or watcher
    # poll span) so the coordinator's handle_rail_event fold links back to it
    # (migration 0010, hard review #6 follow-up).
    traceparent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_treasury_rail_events_unconsumed", "consumed_at", "created_at"),
        # Partial unique: at most one terminal event per transfer; ``dispatched`` is
        # dedup'd by the consumer's claim. Matches alembic 0003 schema.
        Index(
            "ux_treasury_rail_events_terminal",
            "transfer_id",
            "kind",
            unique=True,
            postgresql_where="kind IN ('confirmed', 'failed', 'frozen')",
        ),
    )


class FundingIntentRow(Base):
    __tablename__ = "treasury_funding_intents"

    intake_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    dest_venue: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(16))
    amount: Mapped[Decimal] = mapped_column(_AMOUNT)
    ref: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    transfer_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # W3C trace-context header stamped by the bot's FundingIntentClient and
    # extracted by the FundingIntentInbox so request_funding links to the bot's
    # trace across the process boundary (migration 0009, hard review #6).
    traceparent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_treasury_intent_idempotency_key"),
        Index("ix_treasury_intent_pending", "status", "created_at"),
    )
