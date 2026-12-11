"""SqlBookReader against the bot's migrated schema."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

from guardian.infrastructure.book_sql import SqlBookReader, build_engine


NOW = datetime(2026, 8, 9, 15, 40, tzinfo=UTC)


@pytest_asyncio.fixture
async def reader(postgres_url: str):  # type: ignore[no-untyped-def]
    engine = build_engine(postgres_url)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE orders, positions CASCADE"))
    r = SqlBookReader(engine)
    yield r
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE orders, positions CASCADE"))
    await r.close()


async def _position(
    reader: SqlBookReader,
    pid: str,
    state: str,
    *,
    long_qty: str | None,
    short_qty: str | None,
    leg_venues: bool = True,
    symbol: str = "ZBTUSDT",
) -> None:
    async with reader._engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO positions (id, symbol, long_exchange, short_exchange, state, opened_at,
                    long_leg_exchange, long_leg_quantity, short_leg_exchange, short_leg_quantity,
                    funding_received_usd, fees_paid_usd, created_at, updated_at)
                VALUES (:id, :symbol, 'aster', 'phemex', :state, :opened,
                    :long_venue, :long_q, :short_venue, :short_q, 0, 0, :opened, :opened)
                """
            ),
            {
                "id": pid,
                "symbol": symbol,
                "state": state,
                "opened": NOW - timedelta(hours=1),
                "long_venue": "aster" if leg_venues else None,
                "long_q": long_qty,
                "short_venue": "phemex" if leg_venues else None,
                "short_q": short_qty,
            },
        )


async def _order(
    reader: SqlBookReader, oid: str, pid: str | None, *, leg_role: str, state: str, minutes_ago: int
) -> None:
    async with reader._engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO orders (id, client_order_id, position_id, leg_role, exchange, symbol, side, order_type,
                    quantity, state, fees_paid_usd, fees_source, created_at, updated_at)
                VALUES (:id, :id, :pid, :role, 'aster', 'ZBTUSDT', 'long', 'market', 2792, :state, 0, 'unknown', :at, :at)
                """
            ),
            {"id": oid, "pid": pid, "role": leg_role, "state": state, "at": NOW - timedelta(minutes=minutes_ago)},
        )


@pytest.mark.asyncio
async def test_open_legs_reads_only_open_positions_with_signed_quantities(reader: SqlBookReader) -> None:
    await _position(reader, "open-1", "open", long_qty="2792", short_qty="-2792")
    # A second OPEN row on the same symbol is forbidden by migration 0003;
    # legacy rows (no leg venues, short stored positive) get their own symbol.
    await _position(reader, "open-legacy", "open", long_qty="10", short_qty="10", leg_venues=False, symbol="LEGUSDT")
    await _position(reader, "closed-1", "closed", long_qty="5", short_qty="-5")
    await _position(reader, "pending-1", "pending", long_qty=None, short_qty=None)
    # OPEN with no leg quantities cannot happen through the bot, but the reader
    # must not invent a zero leg from it either.
    await _position(reader, "open-empty", "open", long_qty=None, short_qty=None, symbol="EMPTYUSDT")

    book = await reader.open_legs()
    assert book.ok
    legs = sorted((leg.position_id, leg.venue, str(leg.qty)) for leg in book.legs)
    assert legs == [
        ("open-1", "aster", "2792.000000000000000000"),
        ("open-1", "phemex", "-2792.000000000000000000"),
        ("open-legacy", "aster", "10.000000000000000000"),
        ("open-legacy", "phemex", "-10.000000000000000000"),
    ]
    assert all(isinstance(leg.qty, Decimal) for leg in book.legs)


@pytest.mark.asyncio
async def test_open_leg_fills_joins_position_state_and_filters(reader: SqlBookReader) -> None:
    await _position(reader, "failed-1", "failed", long_qty=None, short_qty=None)
    await _order(reader, "o1", "failed-1", leg_role="open_long", state="filled", minutes_ago=50)
    await _order(reader, "o2", "absent-1", leg_role="open_long", state="filled", minutes_ago=30)
    await _order(reader, "o3", "absent-1", leg_role="rollback_long", state="filled", minutes_ago=29)  # not an open leg
    await _order(reader, "o4", "absent-2", leg_role="open_short", state="rejected", minutes_ago=20)  # not filled
    await _order(reader, "o5", "absent-3", leg_role="open_long", state="filled", minutes_ago=90)  # too old
    await _order(reader, "o6", None, leg_role="open_long", state="filled", minutes_ago=10)  # no position id

    fills = await reader.open_leg_fills(since=NOW - timedelta(hours=1))
    assert [(f.position_id, f.position_state) for f in fills] == [("failed-1", "failed"), ("absent-1", None)]
    assert fills[0].symbol == "ZBTUSDT" and fills[0].created_at.tzinfo is not None


@pytest.mark.asyncio
async def test_unreachable_database_raises_fast() -> None:
    reader = SqlBookReader(build_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_timeout_sec=1))
    with pytest.raises(Exception):  # noqa: B017 - any driver error is the point
        await reader.open_legs()
    await reader.close()
