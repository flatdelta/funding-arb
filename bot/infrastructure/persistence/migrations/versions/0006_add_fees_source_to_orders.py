"""add fees_source to orders"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # All existing rows back-fill to 'unknown' via server_default. New rows get
    # their source set explicitly by the entity layer.
    op.add_column(
        "orders",
        sa.Column(
            "fees_source",
            sa.String(16),
            nullable=False,
            server_default="unknown",
        ),
    )


def downgrade() -> None:
    op.drop_column("orders", "fees_source")
