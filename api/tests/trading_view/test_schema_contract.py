"""Schema-drift contract: api SQL <-> bot-published ``v_api_*`` views (#5, #mod-2)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_order_with_fill, insert_position
from api.trading_view.infrastructure.positions_reader import PositionsReader
from api.trading_view.infrastructure.trades_reader import TradesReader


_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


async def test_positions_reader_against_alembic(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    # Empty-schema: the base SELECT + the maker-capture join must parse against
    # the real columns.
    assert await positions_reader.list_open(TEST_MODE) == []
    assert await positions_reader.get_by_id(TEST_MODE, "does-not-exist") is None

    await insert_position(
        session_factory,
        id="p1",
        symbol="BTCUSDT",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    await insert_order_with_fill(session_factory, order_id="o1", position_id="p1", leg_role="long")

    (view,) = await positions_reader.list_open(TEST_MODE)
    assert view.symbol == "BTCUSDT"
    assert await positions_reader.get_by_id(TEST_MODE, "p1") is not None


async def test_trades_reader_against_alembic(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    # Exercise every trades-table SQL path, including the optional filter
    # clauses (each references a column that a migration could drift).
    assert await trades_reader.list_since(TEST_MODE, _EPOCH) == []
    assert (
        await trades_reader.list_since(
            TEST_MODE,
            _EPOCH,
            symbol="BTC",
            long_exchange="binance",
            short_exchange="okx",
            close_reason="target_reached",
        )
        == []
    )
    assert await trades_reader.count_since(TEST_MODE, _EPOCH) == 0
    assert await trades_reader.count_since(TEST_MODE, _EPOCH, symbol="BTC") == 0
    assert await trades_reader.realized_pnl_until(TEST_MODE, _EPOCH) == 0.0


async def test_orphan_orders_reader_against_alembic(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    """Friction reader SQL <-> v_api_orders columns added by bot migration 0016."""
    from datetime import UTC as _UTC
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    from api.tests.trading_view.conftest import insert_order
    from api.trading_view.infrastructure.orphan_orders_reader import OrphanOrdersReader

    reader = OrphanOrdersReader(engine_registry)
    now = _dt.now(_UTC)
    assert await reader.list_orphans(TEST_MODE, since=_EPOCH, until=now, settled_before=now) == []

    at = now - _td(hours=2)
    await insert_order(
        session_factory,
        order_id="contract-o1",
        position_id="contract-ghost",
        leg_role="open_long",
        fees_paid_usd="0.33",
        filled_at=at,
        updated_at=at,
    )
    (row,) = await reader.list_orphans(TEST_MODE, since=_EPOCH, until=now, settled_before=now)
    assert row.order_id == "contract-o1"
    assert row.fill_price == 100.0
    assert row.fees_paid_usd == 0.33
