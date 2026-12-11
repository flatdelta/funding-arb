"""EntryRejectionModel - append-only journal of refused entries."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class EntryRejectionModel(Base):
    __tablename__ = "entry_rejections"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    symbol: Mapped[str] = mapped_column(String(32))
    long_exchange: Mapped[str] = mapped_column(String(32))
    short_exchange: Mapped[str] = mapped_column(String(32))

    # RejectionReason enum value, e.g. "entry_basis_worse_than_expected".
    rejection: Mapped[str] = mapped_column(String(48))
    # The use case's free-form reason - for the prefill check it carries the
    # scan/fresh basis numbers, which exist nowhere else.
    detail: Mapped[str | None] = mapped_column(String(512), nullable=True)

    score: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    scored_basis: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debug repr
        return f"<EntryRejectionModel {self.symbol} {self.rejection} at={self.created_at}>"
