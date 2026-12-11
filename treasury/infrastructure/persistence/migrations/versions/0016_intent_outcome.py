"""intent outcome, hop counts, rejection reason, stranded money (dashboard Movements)"""

from typing import Sequence, Union

from alembic import op


revision: str = "0016_intent_outcome"
down_revision: Union[str, None] = "0015_prefix_join_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INTENTS_WITH_OUTCOME = """
    SELECT q.idempotency_key,
           q.status,
           q.reason,
           q.dest_venue,
           q.currency,
           q.amount,
           q.fees_total,
           q.hops_total,
           q.hops_settled,
           q.outcome,
           CASE WHEN q.outcome IN ('undelivered', 'partial') THEN q.last_stop_venue END AS stranded_at,
           CASE WHEN q.outcome IN ('undelivered', 'partial') THEN q.last_stop_amount END AS stranded_amount,
           q.created_at,
           q.completed_at
    FROM (
        SELECT i.idempotency_key,
               i.status,
               i.reason,
               i.dest_venue,
               i.currency,
               i.amount,
               i.created_at,
               i.completed_at,
               h.fees_total,
               h.hops_total,
               h.hops_settled,
               CASE
                   WHEN i.status = 'rejected' THEN 'rejected'
                   WHEN h.hops_total = 0 THEN 'in_flight'
                   WHEN h.hops_open > 0 THEN 'in_flight'
                   WHEN h.to_dest_settled = 0 THEN 'undelivered'
                   WHEN h.to_dest_settled < h.to_dest_total THEN 'partial'
                   ELSE 'delivered'
               END AS outcome,
               s.dest_venue AS last_stop_venue,
               s.observed_amount AS last_stop_amount
        FROM treasury_funding_intents i
        LEFT JOIN LATERAL (
            SELECT count(*) AS hops_total,
                   count(*) FILTER (WHERE t.state = 'settled') AS hops_settled,
                   count(*) FILTER (WHERE t.state IN ('reserved', 'in_flight')) AS hops_open,
                   count(*) FILTER (WHERE t.dest_venue = i.dest_venue) AS to_dest_total,
                   count(*) FILTER (WHERE t.dest_venue = i.dest_venue AND t.state = 'settled') AS to_dest_settled,
                   CASE
                       WHEN count(*) FILTER (WHERE t.state = 'settled') = 0 THEN NULL
                       WHEN count(*) FILTER (
                           WHERE t.state = 'settled'
                             AND (t.observed_amount IS NULL
                                  OR (t.rail_kind = 'swap' AND t.observed_amount = 0))
                       ) > 0 THEN NULL
                       ELSE sum(t.amount - t.observed_amount) FILTER (WHERE t.state = 'settled')
                   END AS fees_total
            FROM treasury_transfers t
            WHERE starts_with(t.transfer_id, i.idempotency_key || ':')
        ) h ON true
        LEFT JOIN LATERAL (
            SELECT t.dest_venue, t.observed_amount
            FROM treasury_transfers t
            WHERE starts_with(t.transfer_id, i.idempotency_key || ':')
              AND t.state = 'settled'
            ORDER BY t.updated_at DESC, t.transfer_id DESC
            LIMIT 1
        ) s ON true
    ) q
"""

_VIEWS: dict[str, str] = {
    "v_api_treasury_transfers": """
        SELECT transfer_id, state, source_venue, dest_venue, currency,
               dst_currency, amount, observed_amount, fee, rail_kind,
               reason, created_at, updated_at
        FROM treasury_transfers
    """,
    "v_api_treasury_funding_intents": _INTENTS_WITH_OUTCOME,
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
              AND starts_with(t.transfer_id, i.idempotency_key || ':')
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
