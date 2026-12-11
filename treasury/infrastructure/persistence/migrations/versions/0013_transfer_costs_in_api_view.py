"""transfer costs join the read contract"""

from typing import Sequence, Union

from alembic import op


revision: str = "0013_transfer_costs_api_view"
down_revision: Union[str, None] = "0012_capital_and_api_views"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_VIEWS: dict[str, str] = {
    "v_api_treasury_transfers": """
        SELECT transfer_id, state, source_venue, dest_venue, currency,
               dst_currency, amount, observed_amount, fee, rail_kind,
               reason, created_at, updated_at
        FROM treasury_transfers
    """,
    "v_api_treasury_funding_intents": """
        SELECT idempotency_key, status, dest_venue, currency, amount,
               created_at, completed_at
        FROM treasury_funding_intents
    """,
    "v_api_treasury_capital": """
        SELECT created_at, venue, currency, total, in_margin,
               protected_buffer, reserved, in_flight_out, reservable,
               degraded
        FROM treasury_capital_snapshots
    """,
}

_PREV_TRANSFERS = """
    SELECT transfer_id, state, source_venue, dest_venue, currency,
           amount, rail_kind, reason, created_at, updated_at
    FROM treasury_transfers
"""

_GRANT_GUARD = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON {view} TO obs_reader;
    END IF;
END $$;
"""


def upgrade() -> None:
    for name in _VIEWS:
        op.execute(f"DROP VIEW IF EXISTS {name}")
    for name, body in _VIEWS.items():
        op.execute(f"CREATE VIEW {name} AS {body}")
        op.execute(_GRANT_GUARD.format(view=name))


def downgrade() -> None:
    for name in _VIEWS:
        op.execute(f"DROP VIEW IF EXISTS {name}")
    op.execute(f"CREATE VIEW v_api_treasury_transfers AS {_PREV_TRANSFERS}")
    op.execute(f"CREATE VIEW v_api_treasury_funding_intents AS {_VIEWS['v_api_treasury_funding_intents']}")
    op.execute(f"CREATE VIEW v_api_treasury_capital AS {_VIEWS['v_api_treasury_capital']}")
    for name in _VIEWS:
        op.execute(_GRANT_GUARD.format(view=name))
