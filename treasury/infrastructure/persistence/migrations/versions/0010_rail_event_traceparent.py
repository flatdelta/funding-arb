"""treasury_rail_events: W3C traceparent for the settlement-fold hop (#6 follow-up)"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0010_treasury_rail_trace"
down_revision = "0009_treasury_intent_trace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_rail_events",
        sa.Column("traceparent", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("treasury_rail_events", "traceparent")
