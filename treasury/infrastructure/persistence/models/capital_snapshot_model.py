"""SQLAlchemy row for the coordinator's capital snapshot."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class CapitalSnapshotRow(Base):
    __tablename__ = "treasury_capital_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(16), nullable=False)

    total: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    in_margin: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    protected_buffer: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    reserved: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    in_flight_out: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    # Denormalised from the domain @property so SQL consumers never
    # re-implement (and drift from) the reservable formula.
    reservable: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (
        Index("ix_treasury_capital_snapshots_created_at", "created_at"),
        Index("ix_treasury_capital_snapshots_venue_created_at", "venue", "currency", "created_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug repr
        return f"<CapitalSnapshotRow {self.venue}/{self.currency} total={self.total} at={self.created_at}>"
