"""TradeModel - append-only journal entry for a completed trade."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class TradeModel(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Link back to the originating position (not an FK - see module docstring)
    position_id: Mapped[str] = mapped_column(String(64), index=True)

    # Market context
    symbol: Mapped[str] = mapped_column(String(64), index=True)
    long_exchange: Mapped[str] = mapped_column(String(32))
    short_exchange: Mapped[str] = mapped_column(String(32))

    # Times
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    # Prices
    long_entry_price: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    long_exit_price: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    short_entry_price: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    short_exit_price: Mapped[Decimal] = mapped_column(DecimalString(38, 18))

    # Size
    quantity: Mapped[Decimal] = mapped_column(DecimalString(38, 18))

    # PnL breakdown
    funding_received_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    realized_pnl_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18))
    total_fees_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18))

    close_reason: Mapped[str] = mapped_column(String(32))
    close_branch: Mapped[str | None] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<TradeModel id={self.id} symbol={self.symbol} pnl={self.realized_pnl_usd}>"
