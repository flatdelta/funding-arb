"""Integration tests for SqlAlchemy persistence layer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.trade_repository import TradeRecord
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionId, PositionState
from bot.domain.events.position_events import PositionOpened
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


T0 = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position(
    *,
    symbol: str = "BTCUSDT",
    long_price: str = "60000.123456789012345678",
    short_price: str = "60010.987654321098765432",
    qty: str = "0.1",
    opened_at: datetime = T0,
) -> Position:
    pos = Position.new(symbol=Symbol(symbol), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal(qty)),
            price=Price(Decimal(long_price)),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(-Decimal(qty)),
            price=Price(Decimal(short_price)),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=opened_at,
    )
    return pos


# Position Repository


class TestPositionRoundtrip:
    @pytest.mark.asyncio
    async def test_save_and_load_preserves_decimal_precision(self, uow_factory):
        pos = _open_position()
        pos.pull_events()

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)

        assert loaded is not None
        assert loaded.id == pos.id
        assert loaded.state is PositionState.OPEN
        # Decimal precision
        assert loaded.long_leg.price.value == Decimal("60000.123456789012345678")
        assert loaded.short_leg.price.value == Decimal("60010.987654321098765432")
        assert loaded.long_leg.quantity.value == Decimal("0.1")

    @pytest.mark.asyncio
    async def test_save_pending_position(self, uow_factory):
        pos = Position.new(symbol=Symbol("ETHUSDT"), pair=_pair())
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()
        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.state is PositionState.PENDING

    @pytest.mark.asyncio
    async def test_save_closed_position_with_pnl(self, uow_factory):
        pos = _open_position(long_price="100", short_price="100", qty="1")
        pos.pull_events()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("5"),
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.close(
            long_exit_price=Price.of("105"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=T0 + timedelta(hours=24),
        )
        pos.pull_events()

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.state is PositionState.CLOSED
        assert loaded.close_reason is ExitReason.SPREAD_DECAYED
        assert loaded.funding_received.amount == Decimal("5")
        # PnL: long (105 - 100) * 1 + short (100 - 100) * 1 + funding 5 = 10
        assert loaded.realized_pnl().amount == Decimal("10")


class TestPositionQueries:
    @pytest.mark.asyncio
    async def test_list_open(self, uow_factory):
        pos1 = _open_position(symbol="BTCUSDT")
        pos1.pull_events()
        pos2 = _open_position(symbol="ETHUSDT")
        pos2.pull_events()
        pos3 = Position.new(symbol=Symbol("SOLUSDT"), pair=_pair())  # PENDING

        async with uow_factory() as uow:
            await uow.positions.save(pos1)
            await uow.positions.save(pos2)
            await uow.positions.save(pos3)
            await uow.commit()

        async with uow_factory() as uow:
            opens = await uow.positions.list_open()
        assert len(opens) == 2
        syms = {p.symbol.value for p in opens}
        assert syms == {"BTCUSDT", "ETHUSDT"}

    @pytest.mark.asyncio
    async def test_exists_open_for_symbol(self, uow_factory):
        pos = _open_position(symbol="BTCUSDT")
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            assert await uow.positions.exists_open_for_symbol(Symbol("BTCUSDT"))
            assert not await uow.positions.exists_open_for_symbol(Symbol("ETHUSDT"))

    @pytest.mark.asyncio
    async def test_get_nonexistent_returns_none(self, uow_factory):
        async with uow_factory() as uow:
            loaded = await uow.positions.get(PositionId.generate())
        assert loaded is None

    @pytest.mark.asyncio
    async def test_update_existing_position(self, uow_factory):
        """save() on an existing row updates the state it owns."""
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        pos.close(
            long_exit_price=Price(Decimal("61000")),
            short_exit_price=Price(Decimal("61010")),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.state is PositionState.CLOSED
        assert loaded.close_reason is ExitReason.SPREAD_DECAYED

    @pytest.mark.asyncio
    async def test_save_does_not_write_the_derived_totals(self, uow_factory):
        """Funding and fees belong to the ledger and the orders."""
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("3"),
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.funding_received.amount == Decimal("0")


# UoW Event Dispatch


class TestUowEventDispatch:
    @pytest.mark.asyncio
    async def test_events_dispatched_after_commit(self, uow_factory, event_bus):
        pos = _open_position()
        # Position has PositionOpened event pending
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            assert len(event_bus.published) == 0  # not yet
            await uow.commit()

        # After commit, events should be on the bus
        assert len(event_bus.published) == 1
        assert isinstance(event_bus.published[0], PositionOpened)

    @pytest.mark.asyncio
    async def test_rollback_discards_events(self, uow_factory, event_bus):
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.rollback()

        assert len(event_bus.published) == 0


# Trade Repository


class TestTradeRepository:
    @pytest.mark.asyncio
    async def test_append_and_verify_via_sql(self, uow_factory, session_factory):
        trade = TradeRecord(
            position_id=PositionId.generate(),
            symbol=Symbol("BTCUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
            opened_at=T0,
            closed_at=T0 + timedelta(hours=24),
            long_entry_price=Price.of("60000"),
            long_exit_price=Price.of("60500"),
            short_entry_price=Price.of("60010"),
            short_exit_price=Price.of("60510"),
            quantity=Quantity(Decimal("0.1")),
            funding_received=Money.usd("1.5"),
            realized_pnl=Money.usd("1.5"),
            total_fees=Money.usd("0.8"),
            close_reason=ExitReason.SPREAD_DECAYED,
        )
        async with uow_factory() as uow:
            await uow.trades.append(trade)
            await uow.commit()

        # Verify via raw SQL
        from sqlalchemy import text

        async with session_factory() as s:
            row = (await s.execute(text("SELECT * FROM trades LIMIT 1"))).mappings().first()
            assert row is not None
            assert row["symbol"] == "BTCUSDT"
            assert Decimal(row["realized_pnl_usd"]) == Decimal("1.5")


# Support Stores


class TestInversionWatermark:
    @pytest.mark.asyncio
    async def test_set_and_get(self, uow_factory):
        # Need a position row first (FK constraint)
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        ts = T0 + timedelta(hours=3)
        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, ts)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.watermarks.get(pos.id)
        assert loaded is not None
        # Compare ignoring microseconds for SQLite datetime precision
        assert abs((loaded - ts).total_seconds()) < 1

    @pytest.mark.asyncio
    async def test_overwrite_existing_watermark(self, uow_factory):
        """Pins the row-update path in the store (line 65 of sa_inversion_watermark_store.py): the
        second `set(at=...)` with a non-None timestamp must mutate the existing row, not insert a
        duplicate.
        """
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        first = T0 + timedelta(hours=1)
        second = T0 + timedelta(hours=5)
        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, first)
            await uow.commit()
        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, second)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.watermarks.get(pos.id)
        assert loaded is not None
        assert abs((loaded - second).total_seconds()) < 1

    @pytest.mark.asyncio
    async def test_clear_watermark(self, uow_factory):
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, T0)
            await uow.commit()
        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, None)
            await uow.commit()
        async with uow_factory() as uow:
            assert await uow.watermarks.get(pos.id) is None

    @pytest.mark.asyncio
    async def test_nonexistent_returns_none(self, uow_factory):
        async with uow_factory() as uow:
            assert await uow.watermarks.get(PositionId("nope")) is None

    # Row-count contract tests
    # These pin the invariant that the existing get-based assertions cannot
    # pin: row presence <=> inversion is being tracked.

    @pytest.mark.asyncio
    async def test_set_none_does_not_create_row(self, uow_factory, session_factory):
        """set(None) on an empty table must not create a row."""
        from sqlalchemy import func, select

        from bot.infrastructure.persistence.models.support import InversionWatermarkModel

        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, None)
            await uow.commit()

        async with session_factory() as session:
            count = await session.scalar(select(func.count()).select_from(InversionWatermarkModel))
        assert count == 0, "set(None) on empty table must not insert a row"

    @pytest.mark.asyncio
    async def test_set_none_deletes_existing_row(self, uow_factory, session_factory):
        """set(None) after a real watermark must remove the row entirely."""
        from sqlalchemy import func, select

        from bot.infrastructure.persistence.models.support import InversionWatermarkModel

        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, T0)
            await uow.commit()

        # Sanity: row exists at this point.
        async with session_factory() as session:
            count = await session.scalar(select(func.count()).select_from(InversionWatermarkModel))
        assert count == 1

        async with uow_factory() as uow:
            await uow.watermarks.set(pos.id, None)
            await uow.commit()

        async with session_factory() as session:
            count = await session.scalar(select(func.count()).select_from(InversionWatermarkModel))
        assert count == 0, "set(None) must delete an existing row, not NULL it"


class TestFundingLedger:
    @pytest.mark.asyncio
    async def test_set_and_get(self, uow_factory):
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("2.5"),
            )
            await uow.commit()

        async with uow_factory() as uow:
            m = await uow.funding_ledger.get_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
            )
        assert m.amount == Decimal("2.5")

    @pytest.mark.asyncio
    async def test_update_existing(self, uow_factory):
        pos = _open_position()
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("aster"),
                amount=Money.usd("1.0"),
            )
            await uow.commit()
        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("aster"),
                amount=Money.usd("3.0"),
            )
            await uow.commit()

        async with uow_factory() as uow:
            m = await uow.funding_ledger.get_recorded(
                position_id=pos.id,
                exchange=Exchange("aster"),
            )
        assert m.amount == Decimal("3.0")

    @pytest.mark.asyncio
    async def test_nonexistent_returns_zero(self, uow_factory):
        async with uow_factory() as uow:
            m = await uow.funding_ledger.get_recorded(
                position_id=PositionId("nope"),
                exchange=Exchange("binance"),
            )
        assert m.amount == Decimal(0)
