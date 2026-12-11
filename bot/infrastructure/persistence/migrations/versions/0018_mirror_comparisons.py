"""mirror_comparisons - the shadow bot's reason to exist"""

from typing import Sequence, Union

from alembic import op


revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = """
CREATE TABLE mirror_comparisons (
    live_position_id      VARCHAR(64) PRIMARY KEY,
    kind                  VARCHAR(24) NOT NULL,
    symbol                VARCHAR(64) NOT NULL,
    long_exchange         VARCHAR(32) NOT NULL,
    short_exchange        VARCHAR(32) NOT NULL,
    late                  BOOLEAN NOT NULL DEFAULT FALSE,
    unquotable_venue      VARCHAR(32),
    live_close_reason     VARCHAR(32),

    live_opened_at        TIMESTAMPTZ,
    live_created_at       TIMESTAMPTZ,
    live_closed_at        TIMESTAMPTZ,
    mirror_opened_at      TIMESTAMPTZ,
    mirror_closed_at      TIMESTAMPTZ,
    delta_confirm_sec     NUMERIC(18, 6),
    delta_notify_sec      NUMERIC(18, 6),

    quantity              NUMERIC(38, 18),
    live_long_entry       NUMERIC(38, 18),
    live_short_entry      NUMERIC(38, 18),
    sim_long_entry        NUMERIC(38, 18),
    sim_short_entry       NUMERIC(38, 18),
    live_long_exit        NUMERIC(38, 18),
    live_short_exit       NUMERIC(38, 18),
    sim_long_exit         NUMERIC(38, 18),
    sim_short_exit        NUMERIC(38, 18),

    delta_fill_open_long_usd   NUMERIC(38, 18),
    delta_fill_open_short_usd  NUMERIC(38, 18),
    delta_fill_close_long_usd  NUMERIC(38, 18),
    delta_fill_close_short_usd NUMERIC(38, 18),

    live_funding_usd      NUMERIC(38, 18),
    sim_funding_usd       NUMERIC(38, 18),
    delta_funding_usd     NUMERIC(38, 18),
    live_fees_usd         NUMERIC(38, 18),
    sim_fees_usd          NUMERIC(38, 18),
    delta_fees_usd        NUMERIC(38, 18),
    live_realized_usd     NUMERIC(38, 18),
    sim_realized_usd      NUMERIC(38, 18),

    recorded_at           TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL
)
"""


def upgrade() -> None:
    op.execute(_TABLE)
    op.execute("CREATE INDEX ix_mirror_comparisons_closed ON mirror_comparisons (live_closed_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS mirror_comparisons")
