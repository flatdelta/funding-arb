"""shadow-bot feed: state-transition notifications + published row surface"""

from typing import Sequence, Union

from alembic import op


revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_FUNCTION = """
CREATE OR REPLACE FUNCTION shadow_positions_notify() RETURNS trigger AS $$
DECLARE
    evt text;
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.state IS NOT DISTINCT FROM NEW.state THEN
        RETURN NEW;  -- idempotent save: state listed in SET but unchanged
    END IF;
    evt := CASE NEW.state
        WHEN 'open' THEN 'opened'
        WHEN 'closed' THEN 'closed'
        WHEN 'failed' THEN 'failed'
        ELSE NULL  -- pending/unknown are not facts for the mirror
    END;
    IF evt IS NOT NULL THEN
        PERFORM pg_notify(
            'shadow_positions',
            json_build_object('position_id', NEW.id, 'event', evt, 'at', now())::text
        );
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
"""

_TRIGGER = """
CREATE TRIGGER trg_shadow_positions
AFTER INSERT OR UPDATE OF state ON positions
FOR EACH ROW EXECUTE FUNCTION shadow_positions_notify();
"""

_VIEW = """
CREATE VIEW v_shadow_live_positions AS
    SELECT id, symbol, long_exchange, short_exchange, dex_side_kind, state,
           opened_at, closed_at, created_at, updated_at,
           long_leg_quantity, long_leg_price,
           short_leg_quantity, short_leg_price,
           long_exit_price, short_exit_price,
           close_reason, close_branch,
           funding_received_usd, fees_paid_usd
    FROM positions
"""

_GRANT_GUARD = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader') THEN
        GRANT SELECT ON v_shadow_live_positions TO obs_reader;
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(_FUNCTION)
    op.execute("DROP TRIGGER IF EXISTS trg_shadow_positions ON positions")
    op.execute(_TRIGGER)
    op.execute("DROP VIEW IF EXISTS v_shadow_live_positions")
    op.execute(_VIEW)
    op.execute(_GRANT_GUARD)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_shadow_live_positions")
    op.execute("DROP TRIGGER IF EXISTS trg_shadow_positions ON positions")
    op.execute("DROP FUNCTION IF EXISTS shadow_positions_notify()")
