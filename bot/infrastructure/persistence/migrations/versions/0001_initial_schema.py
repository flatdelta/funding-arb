"""create initial schema: positions, trades, inversion_watermarks, funding_ledger_entries"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # positions
    op.create_table(
        "positions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("symbol", sa.String(64), nullable=False, index=True),
        sa.Column("long_exchange", sa.String(32), nullable=False, index=True),
        sa.Column("short_exchange", sa.String(32), nullable=False, index=True),
        sa.Column("dex_side_kind", sa.String(8), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, index=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        # long leg
        sa.Column("long_leg_exchange", sa.String(32), nullable=True),
        sa.Column("long_leg_quantity", sa.String(64), nullable=True),
        sa.Column("long_leg_price", sa.String(64), nullable=True),
        # short leg
        sa.Column("short_leg_exchange", sa.String(32), nullable=True),
        sa.Column("short_leg_quantity", sa.String(64), nullable=True),
        sa.Column("short_leg_price", sa.String(64), nullable=True),
        # exit
        sa.Column("long_exit_price", sa.String(64), nullable=True),
        sa.Column("short_exit_price", sa.String(64), nullable=True),
        sa.Column("close_reason", sa.String(32), nullable=True),
        # tracking
        sa.Column("entry_slippage_fraction", sa.String(64), nullable=True),
        sa.Column("funding_received_usd", sa.String(64), nullable=False, server_default="0"),
        sa.Column("last_basis_divergence_fraction", sa.String(64), nullable=True),
        # audit
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # trades
    op.create_table(
        "trades",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("position_id", sa.String(64), nullable=False, index=True),
        sa.Column("symbol", sa.String(64), nullable=False, index=True),
        sa.Column("long_exchange", sa.String(32), nullable=False),
        sa.Column("short_exchange", sa.String(32), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("long_entry_price", sa.String(64), nullable=False),
        sa.Column("long_exit_price", sa.String(64), nullable=False),
        sa.Column("short_entry_price", sa.String(64), nullable=False),
        sa.Column("short_exit_price", sa.String(64), nullable=False),
        sa.Column("quantity", sa.String(64), nullable=False),
        sa.Column("funding_received_usd", sa.String(64), nullable=False),
        sa.Column("realized_pnl_usd", sa.String(64), nullable=False),
        sa.Column("total_fees_usd", sa.String(64), nullable=False),
        sa.Column("close_reason", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    # inversion_watermarks
    op.create_table(
        "inversion_watermarks",
        sa.Column(
            "position_id",
            sa.String(64),
            sa.ForeignKey("positions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )

    # funding_ledger_entries
    op.create_table(
        "funding_ledger_entries",
        sa.Column(
            "position_id",
            sa.String(64),
            sa.ForeignKey("positions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("exchange", sa.String(32), primary_key=True),
        sa.Column("recorded_amount_usd", sa.String(64), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("funding_ledger_entries")
    op.drop_table("inversion_watermarks")
    op.drop_table("trades")
    op.drop_table("positions")
