"""capital snapshots at rest + one read-contract view set"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0012_capital_and_api_views"
down_revision: Union[str, None] = "0011_obs_read_views"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NUM = sa.Numeric(38, 18)

_VIEWS: dict[str, str] = {
    "v_api_treasury_transfers": """
        SELECT transfer_id, state, source_venue, dest_venue, currency,
               amount, rail_kind, reason, created_at, updated_at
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

_GRANT_GUARD = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON {view} TO obs_reader;
    END IF;
END $$;
"""


def upgrade() -> None:
    op.create_table(
        "treasury_capital_snapshots",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("venue", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(16), nullable=False),
        sa.Column("total", _NUM, nullable=False),
        sa.Column("in_margin", _NUM, nullable=False),
        sa.Column("protected_buffer", _NUM, nullable=False),
        sa.Column("reserved", _NUM, nullable=False),
        sa.Column("in_flight_out", _NUM, nullable=False),
        # Denormalised on purpose: reservable is a @property on the domain
        # object; persisting it means SQL consumers (view, UI, operator psql)
        # never re-implement the formula and drift.
        sa.Column("reservable", _NUM, nullable=False),
        sa.Column("degraded", sa.Boolean, nullable=False),
    )
    op.create_index("ix_treasury_capital_snapshots_created_at", "treasury_capital_snapshots", ["created_at"])
    op.create_index(
        "ix_treasury_capital_snapshots_venue_created_at",
        "treasury_capital_snapshots",
        ["venue", "currency", "created_at"],
    )

    op.execute("DROP VIEW IF EXISTS v_obs_treasury_transfers")
    op.execute("DROP VIEW IF EXISTS v_obs_treasury_funding_intents")
    for name, body in _VIEWS.items():
        op.execute(f"CREATE VIEW {name} AS {body}")
        op.execute(_GRANT_GUARD.format(view=name))


def downgrade() -> None:
    for name in reversed(list(_VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")
    op.execute(
        "CREATE VIEW v_obs_treasury_transfers AS "
        "SELECT transfer_id, state, source_venue, dest_venue, currency, "
        "amount, rail_kind, reason, created_at, updated_at FROM treasury_transfers"
    )
    op.execute(
        "CREATE VIEW v_obs_treasury_funding_intents AS "
        "SELECT idempotency_key, status, dest_venue, currency, amount, "
        "created_at, completed_at FROM treasury_funding_intents"
    )
    op.drop_index("ix_treasury_capital_snapshots_venue_created_at", table_name="treasury_capital_snapshots")
    op.drop_index("ix_treasury_capital_snapshots_created_at", table_name="treasury_capital_snapshots")
    op.drop_table("treasury_capital_snapshots")
