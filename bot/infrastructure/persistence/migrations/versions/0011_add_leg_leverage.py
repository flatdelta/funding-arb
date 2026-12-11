"""add per-leg leverage to positions (pre_liq defect-1)"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LEV = sa.Numeric(38, 18)


def upgrade() -> None:
    op.add_column("positions", sa.Column("long_leg_leverage", _LEV, nullable=True))
    op.add_column("positions", sa.Column("short_leg_leverage", _LEV, nullable=True))


def downgrade() -> None:
    op.drop_column("positions", "short_leg_leverage")
    op.drop_column("positions", "long_leg_leverage")
