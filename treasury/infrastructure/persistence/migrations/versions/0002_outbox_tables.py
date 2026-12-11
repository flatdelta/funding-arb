"""outbox transport: dispatch_commands + rail_events"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0002_treasury_outbox"
down_revision = "0001_treasury"
branch_labels = None
depends_on = None

_AMOUNT = sa.Numeric(38, 18)


def upgrade() -> None:
    op.create_table(
        "treasury_dispatch_commands",
        sa.Column("command_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("transfer_id", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("source_venue", sa.String(32), nullable=False),
        sa.Column("dest_venue", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(16), nullable=False),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rail_ref", sa.String(128), nullable=True),
        sa.Column("error", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_treasury_dispatch_idempotency_key"),
    )
    op.create_index(
        "ix_treasury_dispatch_pending",
        "treasury_dispatch_commands",
        ["status", "created_at"],
    )
    op.create_table(
        "treasury_rail_events",
        sa.Column("event_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("transfer_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("rail_ref", sa.String(128), nullable=True),
        sa.Column("observed_amount", _AMOUNT, nullable=True),
        sa.Column("fee", _AMOUNT, nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_treasury_rail_events_unconsumed",
        "treasury_rail_events",
        ["consumed_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_treasury_rail_events_unconsumed", table_name="treasury_rail_events")
    op.drop_table("treasury_rail_events")
    op.drop_index("ix_treasury_dispatch_pending", table_name="treasury_dispatch_commands")
    op.drop_table("treasury_dispatch_commands")
