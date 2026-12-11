"""Support tables for stateless-service state:
* InversionWatermarkModel -- one row per position, tracks when the
  ExitPolicy first saw an inverted spread.
* FundingLedgerEntryModel -- one row per (position, exchange), tracks
  cumulative funding already applied to the Position aggregate.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class InversionWatermarkModel(Base):
    __tablename__ = "inversion_watermarks"

    position_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("positions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<InversionWatermark pos={self.position_id} started_at={self.started_at}>"


class FundingLedgerEntryModel(Base):
    __tablename__ = "funding_ledger_entries"

    position_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("positions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    exchange: Mapped[str] = mapped_column(String(32), primary_key=True)
    recorded_amount_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    # Set on every write through the FundingLedger port. NULLable for backward
    # compat with rows written before migration 0007.
    recorded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    def __repr__(self) -> str:
        return (
            f"<FundingLedger pos={self.position_id} exch={self.exchange} "
            f"amount={self.recorded_amount_usd} at={self.recorded_at}>"
        )
