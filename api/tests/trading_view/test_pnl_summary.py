"""GetPnLSummaryInteractor - pure folding tests against seeded TradeView data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_trade
from api.trading_view.application.interactors.trades_queries import (
    GetPnLSummaryInteractor,
)
from api.trading_view.infrastructure.equity_reader import InitialCapitalReader
from api.trading_view.infrastructure.trades_reader import TradesReader


pytestmark = pytest.mark.asyncio


_NOW = datetime.now(UTC)


async def _seed_two_trades(sf: async_sessionmaker[AsyncSession]) -> None:
    base = _NOW - timedelta(hours=10)
    await insert_trade(
        sf,
        position_id="t1",
        symbol="BTCUSDT",
        long_exchange="hyperliquid",
        short_exchange="binance",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="2.00",
        funding_received_usd="0.30",
        total_fees_usd="0.10",
    )
    await insert_trade(
        sf,
        position_id="t2",
        symbol="ETHUSDT",
        long_exchange="hyperliquid",
        short_exchange="okx",
        opened_at=base + timedelta(hours=2),
        closed_at=base + timedelta(hours=4),
        realized_pnl_usd="-0.50",
        funding_received_usd="0.20",
        total_fees_usd="0.05",
    )


async def test_summary_aggregates_realized_funding_fees(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    await _seed_two_trades(session_factory)
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)
    agg = await interactor.execute(TEST_MODE, period="30d")

    assert agg.trade_count == 2
    assert agg.realized_pnl_usd == pytest.approx(1.50)
    assert agg.funding_pnl_usd == pytest.approx(0.50)
    assert agg.fees_usd == pytest.approx(0.15)


async def test_summary_groups_by_symbol(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    await _seed_two_trades(session_factory)
    agg = await GetPnLSummaryInteractor(trades_reader, initial_capital_reader).execute(TEST_MODE, period="30d")
    assert agg.by_symbol == {
        "BTCUSDT": pytest.approx(2.00),
        "ETHUSDT": pytest.approx(-0.50),
    }


async def test_summary_groups_by_exchange_per_leg(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    await _seed_two_trades(session_factory)
    agg = await GetPnLSummaryInteractor(trades_reader, initial_capital_reader).execute(TEST_MODE, period="30d")

    # hyperliquid is the long leg in both trades - sums all PnL
    assert agg.by_long_exchange == {"hyperliquid": pytest.approx(1.50)}
    # short legs split across binance and okx
    assert agg.by_short_exchange == {
        "binance": pytest.approx(2.00),
        "okx": pytest.approx(-0.50),
    }


async def test_today_period_excludes_older_trades(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    # one trade today (within last 24h)
    await insert_trade(
        session_factory,
        position_id="recent",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=_NOW - timedelta(hours=2),
        closed_at=_NOW - timedelta(hours=1),
        realized_pnl_usd="3.00",
    )
    # one trade 5 days ago
    old = _NOW - timedelta(days=5)
    await insert_trade(
        session_factory,
        position_id="old",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=old,
        closed_at=old + timedelta(hours=1),
        realized_pnl_usd="100.00",
    )

    agg = await GetPnLSummaryInteractor(trades_reader, initial_capital_reader).execute(TEST_MODE, period="today")
    assert agg.trade_count == 1
    assert agg.realized_pnl_usd == pytest.approx(3.00)


async def test_period_all_includes_everything(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    very_old = datetime(2020, 1, 1, tzinfo=UTC)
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
    agg = await GetPnLSummaryInteractor(trades_reader, initial_capital_reader).execute(TEST_MODE, period="all")
    assert agg.trade_count == 1


async def test_unsupported_period_raises(
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)
    with pytest.raises(ValueError):
        await interactor.execute(TEST_MODE, period="never")


async def test_empty_journal_returns_zeros(
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    agg = await GetPnLSummaryInteractor(trades_reader, initial_capital_reader).execute(TEST_MODE, period="30d")
    assert agg.trade_count == 0
    assert agg.realized_pnl_usd == 0.0
    assert agg.by_symbol == {}


async def test_custom_window_folds_only_in_window_trades(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    await _seed_two_trades(session_factory)
    base = _NOW - timedelta(hours=10)
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)

    # Window covers t1 (closed base+1h) but ends exactly at t2's close
    # (base+4h) - the exclusive bound must drop t2.
    agg = await interactor.execute(TEST_MODE, since=base, until=base + timedelta(hours=4))
    assert agg.period == "custom"
    assert agg.since == base
    assert agg.until == base + timedelta(hours=4)
    assert agg.trade_count == 1
    assert agg.realized_pnl_usd == pytest.approx(2.00)
    assert agg.by_symbol == {"BTCUSDT": pytest.approx(2.00)}


async def test_custom_window_anchors_equity_at_until(
    tmp_path,
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    from api.tests.trading_view.test_equity import _write_capital_config

    await _seed_two_trades(session_factory)
    base = _NOW - timedelta(hours=10)
    config = _write_capital_config(tmp_path / "config.json", 1000.0)
    interactor = GetPnLSummaryInteractor(trades_reader, InitialCapitalReader({TEST_MODE: config}))

    # Equity at the window's end: only t1 (+2.00) has closed before base+4h -
    # t2 (closed exactly at the exclusive bound) stays out of both the fold and
    # the equity anchor.
    agg = await interactor.execute(TEST_MODE, since=base, until=base + timedelta(hours=4))
    assert agg.equity_usd == pytest.approx(1002.0)
    assert agg.realized_pnl_pct == pytest.approx(2.0 / 1002.0 * 100.0)


async def test_custom_window_requires_both_bounds(
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)
    with pytest.raises(ValueError, match="both since and until"):
        await interactor.execute(TEST_MODE, since=_NOW - timedelta(days=1))
    with pytest.raises(ValueError, match="both since and until"):
        await interactor.execute(TEST_MODE, until=_NOW)


async def test_custom_window_rejects_inverted_bounds(
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)
    with pytest.raises(ValueError, match="strictly before"):
        await interactor.execute(TEST_MODE, since=_NOW, until=_NOW)
