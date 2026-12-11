from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.trade_repository import TradeRecord
from bot.application.use_cases.daily_pnl import DailyPnLTracker, utc_midnight_for
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


def _trade(*, closed_at: datetime, pnl: str) -> TradeRecord:
    """Minimal trade with a specific closed_at + realized PnL."""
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
        funding_received=Money(Decimal("1")),
        realized_pnl=Money(Decimal(pnl)),
        total_fees=Money(Decimal("0.5")),
        close_reason=ExitReason.SPREAD_DECAYED,
    )


# utc_midnight_for helper


class TestUtcMidnightHelper:
    def test_sharp_midnight_returns_same_day(self) -> None:
        t = datetime(2026, 4, 22, 0, 0, tzinfo=UTC)
        assert utc_midnight_for(t) == t

    def test_late_day_returns_00_00_same_day(self) -> None:
        t = datetime(2026, 4, 22, 23, 59, tzinfo=UTC)
        assert utc_midnight_for(t) == datetime(2026, 4, 22, 0, 0, tzinfo=UTC)


# pnl_today


class TestPnlToday:
    @pytest.mark.asyncio
    async def test_empty_repo_returns_zero(self) -> None:
        clock = FakeClock(current=datetime(2026, 4, 22, 12, 0, tzinfo=UTC))
        trades = FakeTradeRepository()
        tracker = DailyPnLTracker(uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock)

        pnl = await tracker.pnl_today()
        assert pnl.amount == Decimal(0)

    @pytest.mark.asyncio
    async def test_trades_today_summed(self) -> None:
        clock = FakeClock(current=datetime(2026, 4, 22, 12, 0, tzinfo=UTC))
        trades = FakeTradeRepository()
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 3, 0, tzinfo=UTC), pnl="10"))
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 7, 0, tzinfo=UTC), pnl="-5"))
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 11, 0, tzinfo=UTC), pnl="3.5"))
        tracker = DailyPnLTracker(uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock)

        pnl = await tracker.pnl_today()
        assert pnl.amount == Decimal("8.5")

    @pytest.mark.asyncio
    async def test_yesterday_trades_excluded(self) -> None:
        clock = FakeClock(current=datetime(2026, 4, 22, 0, 0, 1, tzinfo=UTC))
        trades = FakeTradeRepository()
        # Just before today's midnight - excluded
        await trades.append(_trade(closed_at=datetime(2026, 4, 21, 23, 59, 59, tzinfo=UTC), pnl="-100"))
        # Just after today's midnight - included
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 0, 0, 0, tzinfo=UTC), pnl="5"))
        tracker = DailyPnLTracker(uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock)

        pnl = await tracker.pnl_today()
        assert pnl.amount == Decimal("5")

    @pytest.mark.asyncio
    async def test_negative_pnl_summed(self) -> None:
        """Losses aggregate as negative numbers - kill-switch compares to limit."""
        clock = FakeClock(current=datetime(2026, 4, 22, 18, 0, tzinfo=UTC))
        trades = FakeTradeRepository()
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 1, 0, tzinfo=UTC), pnl="-200"))
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 2, 0, tzinfo=UTC), pnl="-150"))
        tracker = DailyPnLTracker(uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock)

        pnl = await tracker.pnl_today()
        assert pnl.amount == Decimal("-350")


# day_rollover_hour_utc


class TestRolloverHour:
    @pytest.mark.asyncio
    async def test_rollover_6_shifts_boundary(self) -> None:
        clock = FakeClock(current=datetime(2026, 4, 22, 10, 0, tzinfo=UTC))
        trades = FakeTradeRepository()
        # 05:00 on 22 Apr is before today's 06:00 rollover - excluded
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 5, 0, tzinfo=UTC), pnl="-99"))
        # 07:00 on 22 Apr is after rollover - included
        await trades.append(_trade(closed_at=datetime(2026, 4, 22, 7, 0, tzinfo=UTC), pnl="3"))
        tracker = DailyPnLTracker(
            uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock, day_rollover_hour_utc=6
        )

        pnl = await tracker.pnl_today()
        assert pnl.amount == Decimal("3")

    def test_invalid_rollover_hour_raises(self) -> None:
        clock = FakeClock(current=datetime.now(tz=UTC))
        trades = FakeTradeRepository()
        with pytest.raises(ValueError, match="day_rollover_hour_utc"):
            DailyPnLTracker(
                uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock, day_rollover_hour_utc=24
            )
        with pytest.raises(ValueError, match="day_rollover_hour_utc"):
            DailyPnLTracker(
                uow_factory=make_uow_factory(FakePositionRepository(), trades), clock=clock, day_rollover_hour_utc=-1
            )
