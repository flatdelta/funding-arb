"""simulated treasury transfers for dry_run's books"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "simulated_transfers",
        sa.Column("id", sa.String(length=64), primary_key=True),
        # The bot's idempotency key: one top-up per (venue, window).
        sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("source_venue", sa.String(length=32), nullable=False),
        sa.Column("dest_venue", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=16), nullable=False),
        # What left the source, and what the rails deliver after every hop's
        # flat fee and percentage. The difference is the cost of moving it.
        sa.Column("sent_usd", sa.Numeric(36, 18), nullable=False),
        sa.Column("delivered_usd", sa.Numeric(36, 18), nullable=False),
        sa.Column("hops", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(length=16), nullable=False),  # in_flight | settled
        sa.Column("planned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("arrives_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("symbol", sa.String(length=32), nullable=True),  # what asked for it
    )
    op.create_index("ix_simulated_transfers_state", "simulated_transfers", ["state"])
    op.create_index("ix_simulated_transfers_planned_at", "simulated_transfers", ["planned_at"])


def downgrade() -> None:
    op.drop_index("ix_simulated_transfers_planned_at", table_name="simulated_transfers")
    op.drop_index("ix_simulated_transfers_state", table_name="simulated_transfers")
    op.drop_table("simulated_transfers")
