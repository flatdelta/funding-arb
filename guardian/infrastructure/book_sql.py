"""The bot's book, read straight from Postgres."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from guardian.domain.churn import OpenLegFill
from guardian.domain.exposure import BookLeg, BookRead


_OPEN_LEGS = text(
    """
    SELECT id, symbol,
           COALESCE(long_leg_exchange, long_exchange)   AS long_venue,
           long_leg_quantity,
           COALESCE(short_leg_exchange, short_exchange) AS short_venue,
           short_leg_quantity
    FROM positions
    WHERE state = 'open'
    ORDER BY opened_at NULLS LAST, id
    """
)

_OPEN_LEG_FILLS = text(
    """
    SELECT o.symbol, o.position_id, o.created_at, p.state AS position_state
    FROM orders o
    LEFT JOIN positions p ON p.id = o.position_id
    WHERE o.created_at >= :since
      AND o.leg_role IN ('open_long', 'open_short')
      AND o.state = 'filled'
      AND o.position_id IS NOT NULL
    ORDER BY o.created_at
    """
)


def build_engine(url: str, *, connect_timeout_sec: int = 5) -> AsyncEngine:
    """A small pool with a short connect timeout: a down Postgres must fail the poll in seconds, not
    hang it.
    """
    return create_async_engine(
        url,
        pool_size=2,
        max_overflow=0,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={"connect_timeout": connect_timeout_sec},
    )


def _signed(value: Decimal | None, sign: int) -> Decimal:
    if value is None:
        return Decimal(0)
    return abs(Decimal(value)) * sign


class SqlBookReader:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def open_legs(self) -> BookRead:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_OPEN_LEGS)).mappings().all()
        legs: list[BookLeg] = []
        for row in rows:
            long_qty = _signed(row["long_leg_quantity"], +1)
            short_qty = _signed(row["short_leg_quantity"], -1)
            if long_qty != 0:
                legs.append(
                    BookLeg(position_id=row["id"], venue=row["long_venue"], symbol=row["symbol"], qty=long_qty)
                )
            if short_qty != 0:
                legs.append(
                    BookLeg(position_id=row["id"], venue=row["short_venue"], symbol=row["symbol"], qty=short_qty)
                )
        return BookRead(legs=tuple(legs))

    async def open_leg_fills(self, *, since: datetime) -> tuple[OpenLegFill, ...]:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_OPEN_LEG_FILLS, {"since": since})).mappings().all()
        return tuple(
            OpenLegFill(
                symbol=row["symbol"],
                position_id=row["position_id"],
                created_at=row["created_at"],
                position_state=row["position_state"],
            )
            for row in rows
        )

    async def close(self) -> None:
        await self._engine.dispose()
