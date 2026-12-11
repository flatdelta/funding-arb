"""treasury_funding_intents: W3C traceparent for the bot->treasury hop (#6 5/N)"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0009_treasury_intent_trace"
down_revision = "0008_treasury_traceparent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_funding_intents",
        sa.Column("traceparent", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("treasury_funding_intents", "traceparent")
