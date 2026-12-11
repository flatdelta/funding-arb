"""convert legacy varchar(64) decimal columns to numeric on Postgres"""

from typing import Sequence, Union

from alembic import op


revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (table, column) pairs whose model uses DecimalString(38, 18). These map 1:1
# to Numeric(38, 18) on Postgres -- enough range for any leg quantity or USD
# amount the bot books.
_NUMERIC_38_18: tuple[tuple[str, str], ...] = (
    ("positions", "long_leg_quantity"),
    ("positions", "long_leg_price"),
    ("positions", "short_leg_quantity"),
    ("positions", "short_leg_price"),
    ("positions", "long_exit_price"),
    ("positions", "short_exit_price"),
    ("positions", "funding_received_usd"),
    ("positions", "fees_paid_usd"),
    ("orders", "quantity"),
    ("orders", "limit_price"),
    ("orders", "fill_price"),
    ("orders", "filled_quantity"),
    ("orders", "fees_paid_usd"),
    ("trades", "long_entry_price"),
    ("trades", "long_exit_price"),
    ("trades", "short_entry_price"),
    ("trades", "short_exit_price"),
    ("trades", "quantity"),
    ("trades", "funding_received_usd"),
    ("trades", "realized_pnl_usd"),
    ("trades", "total_fees_usd"),
    ("funding_ledger_entries", "recorded_amount_usd"),
)

# DecimalString(20, 10) -- narrower range used for fractional metrics
# (slippage, basis divergence) where (38, 18) would be wasteful.
_NUMERIC_20_10: tuple[tuple[str, str], ...] = (
    ("positions", "entry_slippage_fraction"),
    ("positions", "last_basis_divergence_fraction"),
)

# Columns that carry a NOT NULL default of 0 -- defaults must be dropped before
# the type cast (varchar '0' has no implicit cast to numeric) and re-added
# afterwards.
_DEFAULT_ZERO: tuple[tuple[str, str], ...] = (
    ("positions", "funding_received_usd"),
    ("positions", "fees_paid_usd"),
    ("orders", "fees_paid_usd"),
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for table, col in _DEFAULT_ZERO:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} DROP DEFAULT")

    for table, col in _NUMERIC_38_18:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE numeric(38, 18) USING {col}::numeric")
    for table, col in _NUMERIC_20_10:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE numeric(20, 10) USING {col}::numeric")

    for table, col in _DEFAULT_ZERO:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} SET DEFAULT 0")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for table, col in _DEFAULT_ZERO:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} DROP DEFAULT")

    for table, col in _NUMERIC_38_18 + _NUMERIC_20_10:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE character varying(64) USING {col}::text")

    for table, col in _DEFAULT_ZERO:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {col} SET DEFAULT '0'::character varying")
