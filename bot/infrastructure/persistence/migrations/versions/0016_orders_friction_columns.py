"""widen v_api_orders so failed-entry friction can be measured, not guessed"""

from typing import Sequence, Union

from alembic import op


revision: str = "0016"
down_revision: Union[str, None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_WIDE = """
    SELECT id, position_id, leg_role, state,
           exchange, symbol, side,
           fill_price, filled_quantity, fees_paid_usd,
           created_at, filled_at, updated_at
    FROM orders
"""

_NARROW = """
    SELECT id, position_id, leg_role, state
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
    _recreate(_WIDE)


def downgrade() -> None:
    _recreate(_NARROW)
