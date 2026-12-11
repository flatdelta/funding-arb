"""initial treasury schema: transfers + transfer_events"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0001_treasury"
down_revision = None
branch_labels = None
depends_on = None

_AMOUNT = sa.Numeric(38, 18)


def upgrade() -> None:
    op.create_table(
        "treasury_transfers",
        sa.Column("transfer_id", sa.String(64), primary_key=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("source_venue", sa.String(32), nullable=False),
        sa.Column("dest_venue", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(16), nullable=False),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("rail_ref", sa.String(128), nullable=True),
        sa.Column("observed_amount", _AMOUNT, nullable=True),
        sa.Column("fee", _AMOUNT, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_treasury_transfers_idempotency_key"),
    )
    op.create_index(
        "ix_treasury_transfers_reservation",
        "treasury_transfers",
        ["source_venue", "currency", "state"],
    )
    op.create_table(
        "treasury_transfer_events",
        sa.Column("event_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("transfer_id", sa.String(64), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(48), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.ForeignKeyConstraint(["transfer_id"], ["treasury_transfers.transfer_id"]),
        sa.UniqueConstraint("transfer_id", "seq", name="uq_transfer_event_seq"),
    )
    op.create_index(
        "ix_treasury_transfer_events_transfer_id",
        "treasury_transfer_events",
        ["transfer_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_treasury_transfer_events_transfer_id", table_name="treasury_transfer_events")
    op.drop_table("treasury_transfer_events")
    op.drop_index("ix_treasury_transfers_reservation", table_name="treasury_transfers")
    op.drop_table("treasury_transfers")
