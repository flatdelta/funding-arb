"""GetPnLDailyInteractor - gap-filled daily buckets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_trade
from api.trading_view.application.interactors.trades_queries import (
    GetPnLDailyInteractor,
)
from api.trading_view.infrastructure.equity_reader import InitialCapitalReader
from api.trading_view.infrastructure.trades_reader import TradesReader


pytestmark = pytest.mark.asyncio


async def test_daily_buckets_one_trade_per_day(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    # Trade closed on each of the last 3 days
    for offset in (1, 2, 4):  # day-2 has no trade - gap-fill expected
        closed = anchor - timedelta(days=offset)
        await insert_trade(
            session_factory,
            position_id=f"d{offset}",
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=closed - timedelta(hours=1),
            closed_at=closed,
            realized_pnl_usd=str(offset * 1.0),
            funding_received_usd="0.10",
            total_fees_usd="0.05",
        )

    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, period="7d", now=anchor
    )

    # 7d window from anchor: items cover [anchor - 7d, anchor] inclusive - 8 days
    assert len(result.items) == 8
    by_date = {i.date: i for i in result.items}
    # Days that had a trade
    assert by_date[(anchor - timedelta(days=1)).date()].trade_count == 1
    assert by_date[(anchor - timedelta(days=2)).date()].trade_count == 1
    assert by_date[(anchor - timedelta(days=4)).date()].trade_count == 1
    # Gap-filled day
    assert by_date[(anchor - timedelta(days=3)).date()].trade_count == 0
    assert by_date[(anchor - timedelta(days=3)).date()].realized_pnl_usd == 0.0


async def test_daily_amounts_sum_to_summary_components(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    base = anchor - timedelta(hours=12)
    await insert_trade(
        session_factory,
        position_id="x1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="3.40",
        funding_received_usd="0.30",
        total_fees_usd="0.10",
    )
    await insert_trade(
        session_factory,
        position_id="x2",
        symbol="ETH",
        long_exchange="x",
        short_exchange="y",
        opened_at=base + timedelta(hours=2),
        closed_at=base + timedelta(hours=3),
        realized_pnl_usd="-0.60",
        funding_received_usd="0.10",
        total_fees_usd="0.05",
    )
    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, period="today", now=anchor
    )
    totals_realized = sum(i.realized_pnl_usd for i in result.items)
    totals_funding = sum(i.funding_pnl_usd for i in result.items)
    totals_fees = sum(i.fees_usd for i in result.items)
    totals_basis = sum(i.basis_pnl_usd for i in result.items)
    assert totals_realized == pytest.approx(2.80)
    assert totals_funding == pytest.approx(0.40)
    assert totals_fees == pytest.approx(0.15)
    assert totals_basis == pytest.approx(2.80 - 0.40 + 0.15)


async def test_daily_period_all_starts_at_first_observed_day(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    very_old = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    await insert_trade(
        session_factory,
        position_id="ancient",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=very_old,
        closed_at=very_old + timedelta(hours=1),
        realized_pnl_usd="0.10",
    )
    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, period="all", now=anchor
    )
    assert result.items[0].date == very_old.date()
    assert result.items[-1].date == anchor.date()


async def test_daily_empty_journal_returns_no_items_for_all(
    trades_reader: TradesReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, period="all", now=anchor
    )
    assert result.items == []


async def test_daily_today_returns_two_days_window(
    trades_reader: TradesReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, period="today", now=anchor
    )
    assert {i.date for i in result.items} == {
        anchor.date(),
        (anchor - timedelta(days=1)).date(),
    }
    assert all(i.trade_count == 0 for i in result.items)


async def test_custom_window_buckets_and_exclusive_end(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    since = datetime(2026, 6, 1, tzinfo=UTC)
    until = datetime(2026, 6, 11, tzinfo=UTC)
    closed = datetime(2026, 6, 3, 15, 30, tzinfo=UTC)
    await insert_trade(
        session_factory,
        position_id="c1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=closed - timedelta(hours=2),
        closed_at=closed,
        realized_pnl_usd="3.00",
        funding_received_usd="0.10",
        total_fees_usd="0.05",
    )

    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, since=since, until=until
    )
    assert result.period == "custom"
    assert result.since == since
    assert result.until == until
    assert [i.date.isoformat() for i in result.items][:2] == ["2026-06-01", "2026-06-02"]
    assert len(result.items) == 10
    assert sum(i.trade_count for i in result.items) == 1
    assert result.items[2].realized_pnl_usd == pytest.approx(3.00)


async def test_custom_window_excludes_trades_outside_bounds(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    since = datetime(2026, 6, 1, tzinfo=UTC)
    until = datetime(2026, 6, 3, tzinfo=UTC)
    for pid, closed in (
        ("before", datetime(2026, 5, 30, 12, 0, tzinfo=UTC)),
        ("inside", datetime(2026, 6, 2, 12, 0, tzinfo=UTC)),
        ("after", datetime(2026, 6, 5, 12, 0, tzinfo=UTC)),
    ):
        await insert_trade(
            session_factory,
            position_id=pid,
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=closed - timedelta(hours=1),
            closed_at=closed,
            realized_pnl_usd="1.00",
            funding_received_usd="0.10",
            total_fees_usd="0.05",
        )

    result = await GetPnLDailyInteractor(trades_reader, InitialCapitalReader({})).execute(
        TEST_MODE, since=since, until=until
    )
    assert len(result.items) == 2
    assert sum(i.trade_count for i in result.items) == 1
