"""Integration test for SqlAlchemyTradeRepository.list_since."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.trade_repository import TradeRecord
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.persistence.repositories.sa_trade_repository import (
    SqlAlchemyTradeRepository,
)


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _trade(*, closed_at: datetime, pnl: str) -> TradeRecord:
    return TradeRecord(
        position_id=PositionId.generate(),
        symbol=Symbol("BTCUSDT"),
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        opened_at=closed_at - timedelta(hours=1),
        closed_at=closed_at,
        long_entry_price=Price(Decimal("60000")),
        long_exit_price=Price(Decimal("60010")),
        short_entry_price=Price(Decimal("60000")),
        short_exit_price=Price(Decimal("60010")),
        quantity=Quantity(Decimal("0.01")),
        funding_received=Money(Decimal("0.1")),
        realized_pnl=Money(Decimal(pnl)),
        total_fees=Money(Decimal("0.02")),
        close_reason=ExitReason.SPREAD_DECAYED,
    )


@pytest.mark.asyncio
async def test_list_since_returns_empty_when_no_trades(session_factory) -> None:
    async with session_factory() as session:
        repo = SqlAlchemyTradeRepository(session)
        result = await repo.list_since(ANCHOR)
        assert result == []


@pytest.mark.asyncio
async def test_list_since_filters_by_closed_at(session_factory) -> None:
    async with session_factory() as session:
        repo = SqlAlchemyTradeRepository(session)
        # Three trades at staggered times
        await repo.append(_trade(closed_at=ANCHOR - timedelta(hours=2), pnl="-10"))
        await repo.append(_trade(closed_at=ANCHOR, pnl="20"))
        await repo.append(_trade(closed_at=ANCHOR + timedelta(hours=1), pnl="-5"))
        await session.commit()

        # list_since(ANCHOR) returns the 2nd and 3rd, ascending
        result = await repo.list_since(ANCHOR)
        assert len(result) == 2
        assert result[0].closed_at == ANCHOR
        assert result[1].closed_at == ANCHOR + timedelta(hours=1)
        assert result[0].realized_pnl.amount == Decimal("20")
        assert result[1].realized_pnl.amount == Decimal("-5")


@pytest.mark.asyncio
async def test_list_since_boundary_inclusive(session_factory) -> None:
    async with session_factory() as session:
        repo = SqlAlchemyTradeRepository(session)
        await repo.append(_trade(closed_at=ANCHOR, pnl="1"))
        await session.commit()
        result = await repo.list_since(ANCHOR)
        assert len(result) == 1


@pytest.mark.asyncio
async def test_list_since_accepts_naive_datetime(session_factory) -> None:
    """Impl should tolerate TZ-naive cutoff by treating it as UTC."""
    async with session_factory() as session:
        repo = SqlAlchemyTradeRepository(session)
        await repo.append(_trade(closed_at=ANCHOR, pnl="1"))
        await session.commit()

        naive = ANCHOR.replace(tzinfo=None)
        result = await repo.list_since(naive)
        assert len(result) == 1
