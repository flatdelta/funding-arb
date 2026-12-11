"""funding intent intake: treasury_funding_intents table"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0004_treasury_intent_inbox"
down_revision = "0003_treasury_rail_dedup"
branch_labels = None
depends_on = None

_AMOUNT = sa.Numeric(38, 18)


def upgrade() -> None:
    op.create_table(
        "treasury_funding_intents",
        sa.Column("intake_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("dest_venue", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(16), nullable=False),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("ref", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(128), nullable=True),
        sa.Column("transfer_ids", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_treasury_intent_idempotency_key"),
    )
    op.create_index(
        "ix_treasury_intent_pending",
        "treasury_funding_intents",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_treasury_intent_pending", table_name="treasury_funding_intents")
    op.drop_table("treasury_funding_intents")
