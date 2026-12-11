"""Dry_run's books, read back out of the rows the bot already writes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.persistence.repositories.sa_venue_cash import SqlAlchemyVenueCashReader


T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
EPOCH = datetime(2026, 8, 1, tzinfo=UTC)


def _position(*, long_price: str, short_price: str) -> Position:
    pos = Position.new(
        symbol=Symbol("ONGUSDT"),
        pair=ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("bybit"),
            dex_side=ExchangeKind.DEX,
        ),
    )
    pos.open(
        long_fill=LegFill(
            exchange="aster", side=Side.LONG, quantity=Quantity(Decimal(10)), price=Price.of(long_price)
        ),
        short_fill=LegFill(
            exchange="bybit", side=Side.SHORT, quantity=Quantity(Decimal(-10)), price=Price.of(short_price)
        ),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=T0,
    )
    pos.pull_events()
    return pos


class TestVenueCashReader:
    @pytest.mark.asyncio
    async def test_closed_legs_pay_each_venue_its_own_side(self, uow_factory, session_factory) -> None:
        pos = _position(long_price="100", short_price="100")
        pos.close(
            long_exit_price=Price.of("110"),  # long leg made +10 x 10 = +100
            short_exit_price=Price.of("104"),  # short leg lost (104-100) x 10 = -40
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with session_factory() as session:
            rows = await SqlAlchemyVenueCashReader(session).per_venue(EPOCH)

        assert rows["aster"].realised_basis == Decimal(100)
        assert rows["bybit"].realised_basis == Decimal(-40)
        # Nothing is open, so nothing is holding margin.
        assert rows["aster"].used_margin == Decimal(0)

    @pytest.mark.asyncio
    async def test_open_legs_hold_margin(self, uow_factory, session_factory) -> None:
        pos = _position(long_price="50", short_price="50")
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with session_factory() as session:
            rows = await SqlAlchemyVenueCashReader(session).per_venue(EPOCH)

        assert rows["aster"].used_margin == Decimal(500)
        assert rows["bybit"].used_margin == Decimal(500)
        assert rows["aster"].realised_basis == Decimal(0)

    @pytest.mark.asyncio
    async def test_funding_is_taken_per_leg_not_per_pair(self, uow_factory, session_factory) -> None:
        """The pair's total belongs to the pair; a venue's balance moves by what settled on its leg --
        one side receives while the other pays.
        """
        pos = _position(long_price="100", short_price="100")
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.funding_ledger.set_recorded(
                position_id=pos.id, exchange=Exchange("aster"), amount=Money(Decimal("-3.10"))
            )
            await uow.funding_ledger.set_recorded(
                position_id=pos.id, exchange=Exchange("bybit"), amount=Money(Decimal("8.40"))
            )
            await uow.commit()

        async with session_factory() as session:
            rows = await SqlAlchemyVenueCashReader(session).per_venue(EPOCH)

        assert rows["aster"].funding == Decimal("-3.10")
        assert rows["bybit"].funding == Decimal("8.40")
        assert rows["bybit"].realised == Decimal("8.40")

    @pytest.mark.asyncio
    async def test_a_venue_nobody_touched_has_no_row(self, uow_factory, session_factory) -> None:
        async with session_factory() as session:
            rows = await SqlAlchemyVenueCashReader(session).per_venue(EPOCH)

        assert "kucoin" not in rows

    @pytest.mark.asyncio
    async def test_history_before_the_epoch_belongs_to_a_balance_nobody_seeded(
        self, uow_factory, session_factory
    ) -> None:
        pos = _position(long_price="100", short_price="100")
        pos.close(
            long_exit_price=Price.of("110"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.pull_events()
        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with session_factory() as session:
            later = await SqlAlchemyVenueCashReader(session).per_venue(T0 + timedelta(days=1))

        assert "aster" not in later or later["aster"].realised_basis == Decimal(0)
