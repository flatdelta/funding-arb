"""add unique partial index: one OPEN position per symbol"""

from typing import Sequence, Union

from alembic import op


revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Partial unique index: at most one OPEN position per symbol. SQLite
    # supports this syntax since 3.8.0 (2013).
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_positions_symbol_open ON positions (symbol) WHERE state = 'open'")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_positions_symbol_open")
