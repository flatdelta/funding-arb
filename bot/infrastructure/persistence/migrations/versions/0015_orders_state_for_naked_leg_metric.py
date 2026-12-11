"""expose orders.state so a naked leg can be counted, not guessed"""

from typing import Sequence, Union

from alembic import op


revision: str = "0015"
down_revision: Union[str, None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_WITH_STATE = """
    SELECT id, position_id, leg_role, state
    FROM orders
"""

_WITHOUT_STATE = """
    SELECT id, position_id, leg_role
    FROM orders
"""

_GRANT_GUARD = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON v_api_orders TO obs_reader;
    END IF;
END $$;
"""


def _recreate(body: str) -> None:
    op.execute("DROP VIEW IF EXISTS v_api_orders")
    op.execute(f"CREATE VIEW v_api_orders AS {body}")
    op.execute(_GRANT_GUARD)


def upgrade() -> None:
    _recreate(_WITH_STATE)


def downgrade() -> None:
    _recreate(_WITHOUT_STATE)
