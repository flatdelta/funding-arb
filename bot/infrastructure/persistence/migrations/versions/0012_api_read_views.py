"""publish read-only views for the api (modularity #2)"""

from typing import Sequence, Union

from alembic import op


revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_VIEWS = {
    "v_api_positions": """
        SELECT id, symbol, state, long_exchange, short_exchange, dex_side_kind, opened_at,
               long_leg_quantity, long_leg_price, short_leg_quantity, short_leg_price,
               long_leg_reference_price, short_leg_reference_price,
               funding_received_usd, fees_paid_usd
        FROM positions
    """,
    "v_api_orders": """
        SELECT id, position_id, leg_role
        FROM orders
    """,
    "v_api_order_fills": """
        SELECT order_id, qty, is_maker
        FROM order_fills
    """,
    "v_api_trades": """
        SELECT id, position_id, symbol, long_exchange, short_exchange, opened_at, closed_at,
               long_entry_price, long_exit_price, short_entry_price, short_exit_price,
               quantity, funding_received_usd, realized_pnl_usd, total_fees_usd, close_reason
        FROM trades
    """,
}


def upgrade() -> None:
    for name, body in _VIEWS.items():
        op.execute(f"CREATE VIEW {name} AS {body}")


def downgrade() -> None:
    for name in reversed(list(_VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")
