"""the intent->hops join stops speaking LIKE"""

from typing import Sequence, Union

from alembic import op


revision: str = "0015_prefix_join_hardening"
down_revision: Union[str, None] = "0014_intent_fees_total"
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
        SELECT i.idempotency_key, i.status, i.dest_venue, i.currency,
               i.amount, i.created_at, i.completed_at,
               (SELECT CASE
                    WHEN COUNT(*) = 0 THEN NULL
                    WHEN COUNT(*) FILTER (
                        WHERE t.observed_amount IS NULL
                           OR (t.rail_kind = 'swap' AND t.observed_amount = 0)
                    ) > 0 THEN NULL
                    ELSE SUM(t.amount - t.observed_amount)
                END
                FROM treasury_transfers t
                WHERE t.state = 'settled'
                  AND starts_with(t.transfer_id, i.idempotency_key || ':')
               ) AS fees_total
        FROM treasury_funding_intents i
    """,
    "v_api_treasury_capital": """
        SELECT created_at, venue, currency, total, in_margin,
               protected_buffer, reserved, in_flight_out, reservable,
               degraded
        FROM treasury_capital_snapshots
    """,
}

_PREV_INTENTS = """
    SELECT i.idempotency_key, i.status, i.dest_venue, i.currency,
           i.amount, i.created_at, i.completed_at,
           (SELECT CASE
                WHEN COUNT(*) = 0 THEN NULL
                WHEN COUNT(*) FILTER (
                    WHERE t.observed_amount IS NULL
                       OR (t.rail_kind = 'swap' AND t.observed_amount = 0)
                ) > 0 THEN NULL
                ELSE SUM(t.amount - t.observed_amount)
            END
            FROM treasury_transfers t
            WHERE t.state = 'settled'
              AND t.transfer_id LIKE i.idempotency_key || ':%'
           ) AS fees_total
    FROM treasury_funding_intents i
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
    op.execute(f"CREATE VIEW v_api_treasury_transfers AS {_VIEWS['v_api_treasury_transfers']}")
    op.execute(f"CREATE VIEW v_api_treasury_funding_intents AS {_PREV_INTENTS}")
    op.execute(f"CREATE VIEW v_api_treasury_capital AS {_VIEWS['v_api_treasury_capital']}")
    for name in _VIEWS:
        op.execute(_GRANT_GUARD.format(view=name))
