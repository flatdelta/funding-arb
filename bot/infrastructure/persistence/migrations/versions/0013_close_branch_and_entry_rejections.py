"""close_branch on trades/positions + the entry_rejections journal"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NUM = sa.Numeric(38, 18)


def upgrade() -> None:
    op.add_column("trades", sa.Column("close_branch", sa.String(32), nullable=True))
    op.add_column("positions", sa.Column("close_branch", sa.String(32), nullable=True))

    op.create_table(
        "entry_rejections",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("long_exchange", sa.String(32), nullable=False),
        sa.Column("short_exchange", sa.String(32), nullable=False),
        # RejectionReason enum value ("entry_basis_worse_than_expected" = 31).
        sa.Column("rejection", sa.String(48), nullable=False),
        # The use case's free-form reason string - for the prefill check it
        # carries the scan/fresh basis numbers, which exist nowhere else.
        sa.Column("detail", sa.String(512), nullable=True),
        sa.Column("score", _NUM, nullable=True),
        sa.Column("scored_basis", _NUM, nullable=True),
    )
    op.create_index("ix_entry_rejections_created_at", "entry_rejections", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_entry_rejections_created_at", table_name="entry_rejections")
    op.drop_table("entry_rejections")
    op.drop_column("positions", "close_branch")
    op.drop_column("trades", "close_branch")
