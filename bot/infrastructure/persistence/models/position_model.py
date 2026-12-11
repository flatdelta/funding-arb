"""PositionModel - persistence representation of the Position aggregate."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.column_types import DecimalString


class PositionModel(Base):
    __tablename__ = "positions"

    # Identity
    id: Mapped[str] = mapped_column(String(64), primary_key=True)

    # Market context
    symbol: Mapped[str] = mapped_column(String(64), index=True)
    long_exchange: Mapped[str] = mapped_column(String(32), index=True)
    short_exchange: Mapped[str] = mapped_column(String(32), index=True)
    # "dex" / "cex" / NULL. Vestigial for dex-cex pairs (build_all wrote DEX
    # for both orientations, the API recomputes its own side); NULL = a
    # homogeneous CEX-CEX pair.
    dex_side_kind: Mapped[str | None] = mapped_column(String(8), nullable=True)

    # State machine
    state: Mapped[str] = mapped_column(String(16), index=True)
    #                     ^ pending | open | closed | failed

    # Lifecycle timestamps
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Long leg (populated on open)
    long_leg_exchange: Mapped[str | None] = mapped_column(String(32), nullable=True)
    long_leg_quantity: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    long_leg_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    # The exchange's own order identifier for the long leg (e.g. Binance
    # numeric orderId). Needed by funding-history queries in CCXT/Aster
    # gateways, and by reconciliation after a crash.
    long_leg_exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Mid quote at scoring time -- the price the bot expected to fill at,
    # before slippage. NULL on rows written before migration 0008.
    long_leg_reference_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    # Actual leg leverage captured at open (migration 0011). NULL on legacy
    # rows -> pre_liq math falls back to the config leverage.
    long_leg_leverage: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)

    # Short leg (populated on open)
    short_leg_exchange: Mapped[str | None] = mapped_column(String(32), nullable=True)
    short_leg_quantity: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    short_leg_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    short_leg_exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    short_leg_reference_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    short_leg_leverage: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)

    # Exit snapshot (populated on close)
    long_exit_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    short_exit_price: Mapped[Decimal | None] = mapped_column(DecimalString(38, 18), nullable=True)
    close_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # WHICH exit rule fired - reasons are shared between rules, branches are
    # not. NULL on manual/liquidation/legacy closes.
    close_branch: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Derived / tracking
    entry_slippage_fraction: Mapped[Decimal | None] = mapped_column(DecimalString(20, 10), nullable=True)
    funding_received_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18), default=Decimal(0))
    fees_paid_usd: Mapped[Decimal] = mapped_column(DecimalString(38, 18), default=Decimal(0))
    last_basis_divergence_fraction: Mapped[Decimal | None] = mapped_column(DecimalString(20, 10), nullable=True)

    # Audit
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<PositionModel id={self.id} symbol={self.symbol} state={self.state}>"
