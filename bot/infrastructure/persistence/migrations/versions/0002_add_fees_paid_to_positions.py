"""add fees_paid_usd to positions"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Cumulative fees (entry + exit) paid on the position. Stored as string to
    # preserve Decimal precision in SQLite.
    op.add_column(
        "positions",
        sa.Column(
            "fees_paid_usd",
            sa.String(64),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("positions", "fees_paid_usd")
