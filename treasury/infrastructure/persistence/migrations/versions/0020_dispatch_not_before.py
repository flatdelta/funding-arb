"""treasury_dispatch_commands: a hop may be told to come back later"""

from __future__ import annotations

from typing import Union

import sqlalchemy as sa
from alembic import op


revision: str = "0020_dispatch_not_before"
down_revision: Union[str, None] = "0019_rails_failed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "treasury_dispatch_commands",
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("treasury_dispatch_commands", "not_before")
