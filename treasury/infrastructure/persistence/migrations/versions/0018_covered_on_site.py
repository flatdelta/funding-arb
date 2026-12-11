"""a fulfilled intent whose money never moved is COVERED, not undelivered"""

from typing import Sequence, Union

from alembic import op


revision: str = "0018_covered_on_site"
down_revision: Union[str, None] = "0017_intent_entry_outcome"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The two intent bodies below are 0017's, verbatim, with the outcome verdict
# lifted into a slot: the CASE is one text in one place, and the downgrade
# re-renders the same shapes with the previous verdict instead of carrying a
# second 90-line copy that could drift.
_OUTCOME_SLOT = "@@OUTCOME_CASE@@"

_OUTCOME_CASE = """CASE
                   WHEN i.status = 'rejected' THEN 'rejected'
                   WHEN h.hops_open > 0 THEN 'in_flight'
                   WHEN i.status = 'fulfilled' AND h.hops_settled = 0 THEN 'covered_on_site'
                   WHEN h.hops_total = 0 THEN 'in_flight'
                   WHEN h.to_dest_settled = 0 THEN 'undelivered'
                   WHEN h.to_dest_settled < h.to_dest_total THEN 'partial'
                   ELSE 'delivered'
               END"""

_PREV_OUTCOME_CASE = """CASE
                   WHEN i.status = 'rejected' THEN 'rejected'
                   WHEN h.hops_total = 0 THEN 'in_flight'
                   WHEN h.hops_open > 0 THEN 'in_flight'
                   WHEN h.to_dest_settled = 0 THEN 'undelivered'
                   WHEN h.to_dest_settled < h.to_dest_total THEN 'partial'
                   ELSE 'delivered'
               END"""

_INTENTS_SHAPE = """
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
           q.completed_at,
           q.ref,
           q.entry_symbol,
           CASE
               WHEN q.entry_symbol IS NULL THEN NULL
               WHEN q.outcome NOT IN ('delivered', 'partial') THEN NULL
               WHEN pos.id IS NOT NULL THEN 'opened'
               WHEN att.attempts > 0 THEN 'not_opened'
               WHEN now() < q.created_at + interval '1 hour' THEN 'pending'
               ELSE 'no_attempts'
           END AS entry_outcome,
           pos.id AS entry_position_id,
           pos.opened_at AS entry_opened_at,
           COALESCE(att.attempts, 0) AS entry_attempts,
           att.last_rejection AS entry_last_rejection,
           att.last_attempt_at AS entry_last_attempt_at
    FROM (
        SELECT i.idempotency_key,
               i.status,
               i.reason,
               i.dest_venue,
               i.currency,
               i.amount,
               i.created_at,
               i.completed_at,
               i.ref,
               CASE
                   WHEN i.kind = 'entry' AND i.ref LIKE 'open:%'
                   THEN NULLIF(split_part(i.ref, ':', 2), '')
               END AS entry_symbol,
               h.fees_total,
               h.hops_total,
               h.hops_settled,
               @@OUTCOME_CASE@@ AS outcome,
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
    LEFT JOIN LATERAL (
        SELECT p.id, p.opened_at
        FROM positions p
        WHERE q.entry_symbol IS NOT NULL
          AND p.symbol = q.entry_symbol
          AND (p.long_exchange = q.dest_venue OR p.short_exchange = q.dest_venue)
          AND p.state <> 'failed'
          AND p.opened_at >= q.created_at
          AND p.opened_at < q.created_at + interval '24 hours'
        ORDER BY p.opened_at
        LIMIT 1
    ) pos ON true
    LEFT JOIN LATERAL (
        SELECT count(*) AS attempts,
               max(r.created_at) AS last_attempt_at,
               (array_agg(r.rejection ORDER BY r.created_at DESC))[1] AS last_rejection
        FROM entry_rejections r
        WHERE q.entry_symbol IS NOT NULL
          AND r.symbol = q.entry_symbol
          AND (r.long_exchange = q.dest_venue OR r.short_exchange = q.dest_venue)
          AND r.created_at >= q.created_at
          AND r.created_at < q.created_at + interval '24 hours'
    ) att ON true
"""

_INTENTS_BARE_SHAPE = """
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
           q.completed_at,
           q.ref,
           q.entry_symbol,
           NULL::text AS entry_outcome,
           NULL::text AS entry_position_id,
           NULL::timestamptz AS entry_opened_at,
           0 AS entry_attempts,
           NULL::text AS entry_last_rejection,
           NULL::timestamptz AS entry_last_attempt_at
    FROM (

        SELECT i.idempotency_key,
               i.status,
               i.reason,
               i.dest_venue,
               i.currency,
               i.amount,
               i.created_at,
               i.completed_at,
               i.ref,
               CASE
                   WHEN i.kind = 'entry' AND i.ref LIKE 'open:%'
                   THEN NULLIF(split_part(i.ref, ':', 2), '')
               END AS entry_symbol,
               h.fees_total,
               h.hops_total,
               h.hops_settled,
               @@OUTCOME_CASE@@ AS outcome,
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

_INTENTS_WITH_ENTRY_OUTCOME = _INTENTS_SHAPE.replace(_OUTCOME_SLOT, _OUTCOME_CASE)
_INTENTS_BARE_ENTRY = _INTENTS_BARE_SHAPE.replace(_OUTCOME_SLOT, _OUTCOME_CASE)
_PREV_INTENTS = _INTENTS_SHAPE.replace(_OUTCOME_SLOT, _PREV_OUTCOME_CASE)
_PREV_INTENTS_BARE = _INTENTS_BARE_SHAPE.replace(_OUTCOME_SLOT, _PREV_OUTCOME_CASE)

# The parent lookup is the same exact-prefix join the intents view uses (0015:
# no LIKE, no metacharacter class). ORDER BY length() DESC picks the longest
# matching key, so a key that happens to prefix another can never claim the
# longer one's hops.
_TRANSFERS_WITH_INTENT = """
    SELECT t.transfer_id, t.state, t.source_venue, t.dest_venue, t.currency,
           t.dst_currency, t.amount, t.observed_amount, t.fee, t.rail_kind,
           t.reason, t.created_at, t.updated_at,
           i.idempotency_key AS intent_key,
           i.status AS intent_status,
           i.outcome AS intent_outcome
    FROM treasury_transfers t
    LEFT JOIN LATERAL (
        SELECT v.idempotency_key, v.status, v.outcome
        FROM v_api_treasury_funding_intents v
        WHERE starts_with(t.transfer_id, v.idempotency_key || ':')
        ORDER BY length(v.idempotency_key) DESC
        LIMIT 1
    ) i ON true
"""

_PREV_TRANSFERS = """
    SELECT transfer_id, state, source_venue, dest_venue, currency,
           dst_currency, amount, observed_amount, fee, rail_kind,
           reason, created_at, updated_at
    FROM treasury_transfers
"""

_CAPITAL = """
    SELECT created_at, venue, currency, total, in_margin,
           protected_buffer, reserved, in_flight_out, reservable,
           degraded
    FROM treasury_capital_snapshots
"""

# Dependency order: the transfers view SELECTs from the intents view.
_VIEWS: dict[str, str] = {
    "v_api_treasury_funding_intents": _INTENTS_WITH_ENTRY_OUTCOME,
    "v_api_treasury_transfers": _TRANSFERS_WITH_INTENT,
    "v_api_treasury_capital": _CAPITAL,
}

_PREV_VIEWS: dict[str, str] = {
    "v_api_treasury_funding_intents": _PREV_INTENTS,
    "v_api_treasury_transfers": _PREV_TRANSFERS,
    "v_api_treasury_capital": _CAPITAL,
}

_GRANT_GUARD = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON {view} TO obs_reader;
    END IF;
END $$;
"""


_CONDITIONAL_INTENTS = """
DO $do$
BEGIN
    IF to_regclass('positions') IS NOT NULL
       AND to_regclass('entry_rejections') IS NOT NULL THEN
        EXECUTE $v$CREATE VIEW {name} AS {body}$v$;
    ELSE
        EXECUTE $v$CREATE VIEW {name} AS {bare}$v$;
    END IF;
END
$do$;
"""


def _create(name: str, body: str, bare_body: str) -> None:
    if name == "v_api_treasury_funding_intents":
        # The entry enrichment reads the bot's positions/entry_rejections;
        # where those tables do not exist the view carries the same columns
        # with the enrichment NULLed, so the API contract is uniform.
        op.execute(_CONDITIONAL_INTENTS.format(name=name, body=body, bare=bare_body))
    else:
        op.execute(f"CREATE VIEW {name} AS {body}")
    op.execute(_GRANT_GUARD.format(view=name))


def upgrade() -> None:
    for name in reversed(list(_VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")
    for name, body in _VIEWS.items():
        _create(name, body, _INTENTS_BARE_ENTRY)


def downgrade() -> None:
    for name in reversed(list(_VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS {name}")
    for name, body in _PREV_VIEWS.items():
        _create(name, body, _PREV_INTENTS_BARE)
