"""add exchange_order_ids to positions"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


# Alembic identifiers
revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "positions",
        sa.Column("long_leg_exchange_order_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "positions",
        sa.Column("short_leg_exchange_order_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    # SQLite doesn't support DROP COLUMN before 3.35; Alembic's
    # batch_alter_table works around this. PostgreSQL handles plain drop_column
    # natively.
    with op.batch_alter_table("positions") as batch_op:
        batch_op.drop_column("short_leg_exchange_order_id")
        batch_op.drop_column("long_leg_exchange_order_id")
