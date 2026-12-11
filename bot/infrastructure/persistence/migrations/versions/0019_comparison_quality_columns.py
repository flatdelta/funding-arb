"""mirror_comparisons v2 columns: window-fair funding, close notify, quality"""

from typing import Sequence, Union

from alembic import op


revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE mirror_comparisons ADD COLUMN live_funding_at_open NUMERIC(38, 18)")
    op.execute("ALTER TABLE mirror_comparisons ADD COLUMN delta_notify_close_sec NUMERIC(18, 6)")
    op.execute("ALTER TABLE mirror_comparisons ADD COLUMN quality VARCHAR(32)")
    op.execute(
        "UPDATE mirror_comparisons SET quality = 'funding_sim_broken' "
        "WHERE live_closed_at IS NOT NULL AND mirror_closed_at < '2026-08-12 04:30+00'"
    )
    # Published read surface for the api (same rule as v_api_*): the shadow bot
    # owns the table; the api reads the view.
    op.execute("DROP VIEW IF EXISTS v_api_mirror_comparisons")
    op.execute("CREATE VIEW v_api_mirror_comparisons AS SELECT * FROM mirror_comparisons")
    op.execute(
        """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON v_api_mirror_comparisons TO obs_reader;
    END IF;
END $$;
"""
    )


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_api_mirror_comparisons")
    op.execute("ALTER TABLE mirror_comparisons DROP COLUMN IF EXISTS quality")
    op.execute("ALTER TABLE mirror_comparisons DROP COLUMN IF EXISTS delta_notify_close_sec")
    op.execute("ALTER TABLE mirror_comparisons DROP COLUMN IF EXISTS live_funding_at_open")
