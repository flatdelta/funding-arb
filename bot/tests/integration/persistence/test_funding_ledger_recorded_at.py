"""Integration tests for ``recorded_at`` on the funding ledger."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.persistence.models.support import FundingLedgerEntryModel


T0 = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position(symbol: str = "BTCUSDT", opened_at: datetime = T0) -> Position:
    pos = Position.new(symbol=Symbol(symbol), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            price=Price(Decimal("60000")),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(-Decimal("0.1")),
            price=Price(Decimal("60010")),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=opened_at,
    )
    pos.pull_events()
    return pos


def _to_utc_naive(dt: datetime) -> datetime:
    """Drop tzinfo after converting to UTC."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


class TestFundingLedgerRecordedAt:
    @pytest.mark.asyncio
    async def test_set_recorded_stamps_recorded_at_on_insert(self, uow_factory):
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        before = _to_utc_naive(datetime.now(UTC))
        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("12.5"),
            )
            await uow.commit()
        after = _to_utc_naive(datetime.now(UTC))

        # Read raw row inside the session and extract scalar values before the
        # session closes -- otherwise SQLAlchemy detaches the instance and any
        # attribute access raises DetachedInstanceError.
        async with uow_factory() as uow:
            row = await uow._session.get(
                FundingLedgerEntryModel,
                (pos.id.value, "binance"),
            )
            assert row is not None
            assert row.recorded_at is not None
            recorded = _to_utc_naive(row.recorded_at)

        assert before <= recorded <= after

    @pytest.mark.asyncio
    async def test_set_recorded_refreshes_recorded_at_on_update(self, uow_factory):
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("1.0"),
            )
            await uow.commit()
        async with uow_factory() as uow:
            row = await uow._session.get(
                FundingLedgerEntryModel,
                (pos.id.value, "binance"),
            )
            assert row is not None
            first_at = _to_utc_naive(row.recorded_at)

        # Tiny gap so timestamps are demonstrably different
        await asyncio.sleep(0.01)

        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("3.5"),
            )
            await uow.commit()
        async with uow_factory() as uow:
            row = await uow._session.get(
                FundingLedgerEntryModel,
                (pos.id.value, "binance"),
            )
            assert row is not None
            second_at = _to_utc_naive(row.recorded_at)
            # Read amount inside session too -- it's a column attribute which
            # is fine but extracting eagerly avoids any future surprise
            second_amount = row.recorded_amount_usd

        assert second_at > first_at
        # Amount also updated -- regression guard for existing behaviour
        assert second_amount == Decimal("3.5")

    @pytest.mark.asyncio
    async def test_get_recorded_handles_null_recorded_at(self, uow_factory, session_factory):
        """Pre-migration rows have NULL ``recorded_at``."""
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        # Write a row without recorded_at, bypassing the port
        async with session_factory() as s:
            s.add(
                FundingLedgerEntryModel(
                    position_id=pos.id.value,
                    exchange="binance",
                    recorded_amount_usd=Decimal("8.00"),
                    recorded_at=None,
                )
            )
            await s.commit()

        # Reading via the port must work and return the right amount
        async with uow_factory() as uow:
            money = await uow.funding_ledger.get_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
            )
        assert money.amount == Decimal("8.00")

    @pytest.mark.asyncio
    async def test_recorded_at_is_per_position_per_exchange(self, uow_factory):
        """Each (position, exchange) pair carries its own ``recorded_at``."""
        pos1 = _open_position(symbol="BTCUSDT")
        pos2 = _open_position(symbol="ETHUSDT", opened_at=T0 + timedelta(minutes=1))
        async with uow_factory() as uow:
            await uow.positions.save(pos1)
            await uow.positions.save(pos2)
            await uow.commit()

        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos1.id,
                exchange=Exchange("binance"),
                amount=Money.usd("1.0"),
            )
            await uow.commit()
        await asyncio.sleep(0.01)
        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos2.id,
                exchange=Exchange("binance"),
                amount=Money.usd("2.0"),
            )
            await uow.commit()
        await asyncio.sleep(0.01)
        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos1.id,
                exchange=Exchange("aster"),
                amount=Money.usd("3.0"),
            )
            await uow.commit()

        async with uow_factory() as uow:
            r1 = await uow._session.get(FundingLedgerEntryModel, (pos1.id.value, "binance"))
            r2 = await uow._session.get(FundingLedgerEntryModel, (pos2.id.value, "binance"))
            r3 = await uow._session.get(FundingLedgerEntryModel, (pos1.id.value, "aster"))
            assert r1 is not None and r1.recorded_at is not None
            assert r2 is not None and r2.recorded_at is not None
            assert r3 is not None and r3.recorded_at is not None
            t1 = _to_utc_naive(r1.recorded_at)
            t2 = _to_utc_naive(r2.recorded_at)
            t3 = _to_utc_naive(r3.recorded_at)

        # Strictly increasing in the order we wrote them
        assert t1 < t2 < t3
        # All within a tight window
        assert t3 - t1 < timedelta(seconds=5)


class TestLastRecordedAt:
    @pytest.mark.asyncio
    async def test_returns_the_stamp_written_by_set_recorded(self, uow_factory):
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        before = _to_utc_naive(datetime.now(UTC))
        async with uow_factory() as uow:
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("3.25"),
            )
            await uow.commit()
        after = _to_utc_naive(datetime.now(UTC))

        async with uow_factory() as uow:
            at = await uow.funding_ledger.last_recorded_at(position_id=pos.id, exchange=Exchange("binance"))

        assert at is not None
        assert before <= _to_utc_naive(at) <= after

    @pytest.mark.asyncio
    async def test_a_leg_that_never_paid_is_none(self, uow_factory):
        pos = _open_position()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.funding_ledger.set_recorded(
                position_id=pos.id,
                exchange=Exchange("binance"),
                amount=Money.usd("3.25"),
            )
            await uow.commit()

        async with uow_factory() as uow:
            at = await uow.funding_ledger.last_recorded_at(position_id=pos.id, exchange=Exchange("aster"))

        assert at is None
