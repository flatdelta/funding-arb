"""treasury_dispatch_commands: W3C traceparent for cross-process spans (#6 3/N)"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0008_treasury_traceparent"
down_revision = "0007_treasury_chain_reaper_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_dispatch_commands",
        sa.Column("traceparent", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("treasury_dispatch_commands", "traceparent")
