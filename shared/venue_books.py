"""What a venue holds, as one SQL text both sides read."""

from __future__ import annotations


VENUE_CASH_SQL = """
WITH closed_legs AS (
    SELECT long_exchange AS venue,
           long_leg_quantity * (long_exit_price - long_leg_price) AS basis
    FROM positions
    WHERE state = 'closed' AND long_exit_price IS NOT NULL AND closed_at >= :since
    UNION ALL
    SELECT short_exchange,
           abs(short_leg_quantity) * (short_leg_price - short_exit_price)
    FROM positions
    WHERE state = 'closed' AND short_exit_price IS NOT NULL AND closed_at >= :since
),
open_legs AS (
    SELECT long_exchange AS venue,
           long_leg_quantity * long_leg_price / greatest(coalesce(long_leg_leverage, 1), 1) AS margin
    FROM positions WHERE state = 'open'
    UNION ALL
    SELECT short_exchange,
           abs(short_leg_quantity) * short_leg_price / greatest(coalesce(short_leg_leverage, 1), 1)
    FROM positions WHERE state = 'open'
)
SELECT venue,
       coalesce(sum(basis), 0)  AS realised_basis,
       coalesce(sum(funding), 0) AS funding,
       coalesce(sum(fees), 0)   AS fees,
       coalesce(sum(margin), 0) AS used_margin
FROM (
    SELECT venue, basis, 0 AS funding, 0 AS fees, 0 AS margin FROM closed_legs
    UNION ALL
    SELECT venue, 0, 0, 0, margin FROM open_legs
    UNION ALL
    SELECT exchange, 0, recorded_amount_usd, 0, 0 FROM funding_ledger_entries WHERE recorded_at >= :since
    UNION ALL
    SELECT exchange, 0, 0, coalesce(fees_paid_usd, 0), 0 FROM orders
    WHERE filled_quantity > 0 AND created_at >= :since
) AS all_rows
GROUP BY venue
"""

# Per-venue effect of the simulated movements: the source is out its whole
# `sent` from the moment one is planned, the destination is up its `delivered`
# only once it has arrived.
MOVEMENT_ADJUSTMENTS_SQL = """
SELECT venue, sum(delta) AS delta FROM (
    SELECT source_venue AS venue, -sent_usd AS delta FROM simulated_transfers
    UNION ALL
    SELECT dest_venue, delivered_usd FROM simulated_transfers WHERE arrives_at <= :at
) AS movements
GROUP BY venue
"""

# The same movements, counted only from a capital epoch.
MOVEMENT_ADJUSTMENTS_SINCE_SQL = """
SELECT venue, sum(delta) AS delta FROM (
    SELECT source_venue AS venue, -sent_usd AS delta FROM simulated_transfers
     WHERE planned_at >= :since
    UNION ALL
    SELECT dest_venue, delivered_usd FROM simulated_transfers
     WHERE arrives_at <= :at AND planned_at >= :since
) AS movements
GROUP BY venue
"""
