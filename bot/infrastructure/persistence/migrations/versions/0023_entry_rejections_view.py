"""v_api_entry_rejections: the refusal journal as a published view"""

from typing import Sequence, Union

from alembic import op


revision: str = "0023"
down_revision: Union[str, None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
CREATE VIEW v_api_entry_rejections AS
    SELECT created_at, symbol, long_exchange, short_exchange, rejection, detail
    FROM entry_rejections
"""
    )
    op.execute(
        """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON v_api_entry_rejections TO obs_reader;
    END IF;
END $$;
"""
    )


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_api_entry_rejections")
