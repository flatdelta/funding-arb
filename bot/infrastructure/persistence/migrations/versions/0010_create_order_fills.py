"""create order_fills table"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "order_fills",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "order_id",
            sa.String(64),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("price", sa.Numeric(38, 18), nullable=False),
        sa.Column("qty", sa.Numeric(38, 18), nullable=False),
        # fee_usd is SIGNED - negative for maker rebates (Aster, HL, Lighter).
        sa.Column("fee_usd", sa.Numeric(38, 18), nullable=False),
        sa.Column("fee_currency", sa.String(16), nullable=False),
        sa.Column("is_maker", sa.Boolean, nullable=False),
        sa.Column("exchange_fill_id", sa.String(128), nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "order_id",
            "exchange_fill_id",
            name="uq_order_fills_order_id_exchange_fill_id",
        ),
    )
    op.create_index("ix_order_fills_order_id", "order_fills", ["order_id"])
    op.create_index("ix_order_fills_filled_at", "order_fills", ["filled_at"])
    op.create_index(
        "ix_order_fills_order_id_filled_at",
        "order_fills",
        ["order_id", "filled_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_order_fills_order_id_filled_at", table_name="order_fills")
    op.drop_index("ix_order_fills_filled_at", table_name="order_fills")
    op.drop_index("ix_order_fills_order_id", table_name="order_fills")
    op.drop_table("order_fills")
