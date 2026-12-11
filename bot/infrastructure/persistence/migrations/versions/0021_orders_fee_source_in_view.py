"""publish orders.fees_source on v_api_orders so a zero fee can be read"""

from typing import Sequence, Union

from alembic import op


revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_WITH_FEE_SOURCE = """
    SELECT id, position_id, leg_role, state,
           exchange, symbol, side,
           fill_price, filled_quantity, fees_paid_usd, fees_source,
           created_at, filled_at, updated_at
    FROM orders
"""

# Exactly the 0016 body: downgrade returns the view to that contract.
_WITHOUT_FEE_SOURCE = """
    SELECT id, position_id, leg_role, state,
           exchange, symbol, side,
           fill_price, filled_quantity, fees_paid_usd,
           created_at, filled_at, updated_at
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
    _recreate(_WITH_FEE_SOURCE)


def downgrade() -> None:
    _recreate(_WITHOUT_FEE_SOURCE)
