"""add reference_price to position legs"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Reference prices for legs at the moment the opportunity was scored. NULL
    # = unknown (legacy rows or reconstructed positions).
    op.add_column(
        "positions",
        sa.Column("long_leg_reference_price", sa.Numeric(38, 18), nullable=True),
    )
    op.add_column(
        "positions",
        sa.Column("short_leg_reference_price", sa.Numeric(38, 18), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("positions", "short_leg_reference_price")
    op.drop_column("positions", "long_leg_reference_price")
