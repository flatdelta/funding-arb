"""treasury_transfers: predecessor + chain + dst_currency + rail_kind (B.5b)"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0006_treasury_transfer_chain"
down_revision = "0005_treasury_swap_dispatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_transfers",
        sa.Column("dst_currency", sa.String(16), nullable=True),
    )
    op.add_column(
        "treasury_transfers",
        sa.Column("rail_kind", sa.String(16), nullable=False, server_default="withdraw"),
    )
    op.add_column(
        "treasury_transfers",
        sa.Column("predecessor_transfer_id", sa.String(64), nullable=True),
    )
    op.add_column(
        "treasury_transfers",
        sa.Column("chain_id", sa.String(128), nullable=True),
    )
    op.execute("UPDATE treasury_transfers SET dst_currency = currency WHERE dst_currency IS NULL")
    op.alter_column("treasury_transfers", "dst_currency", nullable=False)
    op.create_index(
        "ix_treasury_transfers_predecessor",
        "treasury_transfers",
        ["predecessor_transfer_id"],
        postgresql_where=sa.text("predecessor_transfer_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_treasury_transfers_predecessor", table_name="treasury_transfers")
    op.drop_column("treasury_transfers", "chain_id")
    op.drop_column("treasury_transfers", "predecessor_transfer_id")
    op.drop_column("treasury_transfers", "rail_kind")
    op.drop_column("treasury_transfers", "dst_currency")
