"""SimulatedTransferModel - dry_run's money in motion."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base


class SimulatedTransferModel(Base):
    __tablename__ = "simulated_transfers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # The bot's own key: one top-up per (venue, window).
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)

    source_venue: Mapped[str] = mapped_column(String(32))
    dest_venue: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(16))

    # What left the source and what the rails deliver. The difference is the
    # cost of moving it - every hop's flat fee and percentage.
    sent_usd: Mapped[Decimal] = mapped_column(Numeric(36, 18))
    delivered_usd: Mapped[Decimal] = mapped_column(Numeric(36, 18))
    hops: Mapped[int] = mapped_column(Integer, default=1)

    state: Mapped[str] = mapped_column(String(16))  # in_flight | settled
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    arrives_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The candidate whose starved leg asked for the money.
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
