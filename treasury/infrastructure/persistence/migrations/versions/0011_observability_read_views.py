"""Read-only views for the observability stack."""

from __future__ import annotations

from alembic import op


revision = "0011_obs_read_views"
down_revision = "0010_treasury_rail_trace"
branch_labels = None
depends_on = None


_VIEWS: dict[str, str] = {
    "v_obs_treasury_transfers": """
        SELECT transfer_id, state, source_venue, dest_venue, currency,
               amount, rail_kind, reason, created_at, updated_at
        FROM treasury_transfers
    """,
    "v_obs_treasury_funding_intents": """
        SELECT idempotency_key, status, dest_venue, currency, amount,
               created_at, completed_at
        FROM treasury_funding_intents
    """,
}


def upgrade() -> None:
    for name, body in _VIEWS.items():
        op.execute(f"CREATE VIEW {name} AS {body}")


def downgrade() -> None:
    for name in reversed(list(_VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")
