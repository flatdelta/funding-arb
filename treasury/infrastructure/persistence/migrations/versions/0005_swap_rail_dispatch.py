"""dispatch_commands: rail_kind + dst_currency for swap-rail"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0005_treasury_swap_dispatch"
down_revision = "0004_treasury_intent_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_dispatch_commands",
        sa.Column("rail_kind", sa.String(16), nullable=False, server_default="withdraw"),
    )
    op.add_column(
        "treasury_dispatch_commands",
        sa.Column("dst_currency", sa.String(16), nullable=True),
    )
    # Backfill legacy rows so dst_currency equals currency. After the backfill
    # the column can be set NOT NULL.
    op.execute("UPDATE treasury_dispatch_commands SET dst_currency = currency WHERE dst_currency IS NULL")
    op.alter_column("treasury_dispatch_commands", "dst_currency", nullable=False)


def downgrade() -> None:
    op.drop_column("treasury_dispatch_commands", "dst_currency")
    op.drop_column("treasury_dispatch_commands", "rail_kind")
