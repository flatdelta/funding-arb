"""treasury_transfers: stuck-chained partial index (B.5b.10)"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0007_treasury_chain_reaper_index"
down_revision = "0006_treasury_transfer_chain"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_treasury_transfers_stuck_chained",
        "treasury_transfers",
        ["created_at"],
        postgresql_where=sa.text("state = 'reserved' AND predecessor_transfer_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_treasury_transfers_stuck_chained", table_name="treasury_transfers")
