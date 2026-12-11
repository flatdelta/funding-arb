"""rail_events: partial unique index for terminal-kind dedup"""

from __future__ import annotations

from alembic import op


revision = "0003_treasury_rail_dedup"
down_revision = "0002_treasury_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ux_treasury_rail_events_terminal",
        "treasury_rail_events",
        ["transfer_id", "kind"],
        unique=True,
        postgresql_where="kind IN ('confirmed', 'failed', 'frozen')",
    )


def downgrade() -> None:
    op.drop_index("ux_treasury_rail_events_terminal", table_name="treasury_rail_events")
