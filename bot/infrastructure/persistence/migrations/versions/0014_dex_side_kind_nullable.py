"""positions.dex_side_kind becomes nullable - NULL = homogeneous pair"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("positions", "dex_side_kind", existing_type=sa.String(8), nullable=True)


def downgrade() -> None:
    # Backfill NULLs before restoring NOT NULL - rows written by the flagged
    # code would otherwise block the downgrade.
    op.execute("UPDATE positions SET dex_side_kind = 'dex' WHERE dex_side_kind IS NULL")
    op.alter_column("positions", "dex_side_kind", existing_type=sa.String(8), nullable=False)
