"""Adds an append/update audit trail of every order submission attempt. Unlike trades (which are
append-only once the position closes), orders are mutable: PENDING -> SUBMITTED ->
FILLED/REJECTED/UNKNOWN/etc.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "orders",
        # Identity
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("client_order_id", sa.String(64), nullable=False),
        sa.Column("position_id", sa.String(64), nullable=True),
        # Classification
        sa.Column("leg_role", sa.String(32), nullable=False),
        sa.Column("exchange", sa.String(32), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("order_type", sa.String(8), nullable=False),
        # Request
        sa.Column("quantity", sa.String(64), nullable=False),
        sa.Column("limit_price", sa.String(64), nullable=True),
        # State machine
        sa.Column("state", sa.String(16), nullable=False),
        # Exchange echo / fill
        sa.Column("exchange_order_id", sa.String(128), nullable=True),
        sa.Column("fill_price", sa.String(64), nullable=True),
        sa.Column("filled_quantity", sa.String(64), nullable=True),
        sa.Column(
            "fees_paid_usd",
            sa.String(64),
            nullable=False,
            server_default="0",
        ),
        # Error trail
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(1024), nullable=True),
        # Audit timestamps
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # Idempotency lookup by client_order_id (unique).
    op.create_index(
        "ix_orders_client_order_id",
        "orders",
        ["client_order_id"],
        unique=True,
    )

    # Common filter columns.
    op.create_index("ix_orders_position_id", "orders", ["position_id"])
    op.create_index("ix_orders_state", "orders", ["state"])
    op.create_index("ix_orders_exchange", "orders", ["exchange"])
    op.create_index("ix_orders_symbol", "orders", ["symbol"])
    op.create_index("ix_orders_exchange_order_id", "orders", ["exchange_order_id"])
    op.create_index("ix_orders_updated_at", "orders", ["updated_at"])

    # Reconciliation sweep (state, updated_at) composite.
    op.create_index(
        "ix_orders_state_updated_at",
        "orders",
        ["state", "updated_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_orders_state_updated_at", table_name="orders")
    op.drop_index("ix_orders_updated_at", table_name="orders")
    op.drop_index("ix_orders_exchange_order_id", table_name="orders")
    op.drop_index("ix_orders_symbol", table_name="orders")
    op.drop_index("ix_orders_exchange", table_name="orders")
    op.drop_index("ix_orders_state", table_name="orders")
    op.drop_index("ix_orders_position_id", table_name="orders")
    op.drop_index("ix_orders_client_order_id", table_name="orders")
    op.drop_table("orders")
