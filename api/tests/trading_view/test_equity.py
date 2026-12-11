"""Equity surfacing on /pnl/summary and /positions/open."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_position, insert_trade
from api.trading_view.application.equity import compute_equity, safe_pct
from api.trading_view.application.interactors.positions_queries import (
    GetOpenPositionsInteractor,
)
from api.trading_view.application.interactors.trades_queries import (
    GetPnLDailyInteractor,
    GetPnLSummaryInteractor,
    ListTradesInteractor,
)
from api.trading_view.infrastructure.equity_reader import InitialCapitalReader
from api.trading_view.infrastructure.positions_reader import PositionsReader
from api.trading_view.infrastructure.trades_reader import TradesReader


pytestmark = pytest.mark.asyncio


def _write_capital_config(path: Path, capital: float | None) -> Path:
    payload: dict[str, object] = {}
    if capital is not None:
        payload["initial_capital"] = capital
    path.write_bytes(orjson.dumps(payload))
    return path


async def test_pnl_summary_returns_equity_when_capital_configured(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    tmp_path: Path,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    base = anchor - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="t1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="50.00",
        funding_received_usd="10.00",
        total_fees_usd="2.00",
    )

    config = _write_capital_config(tmp_path / "config.json", 1000.0)
    capital_reader = InitialCapitalReader({TEST_MODE: config})
    interactor = GetPnLSummaryInteractor(trades_reader, capital_reader)

    agg = await interactor.execute(TEST_MODE, period="30d", now=anchor)
    assert agg.equity_usd == pytest.approx(1050.0)
    assert agg.realized_pnl_pct == pytest.approx(50.0 / 1050.0 * 100.0)
    assert agg.funding_pnl_pct == pytest.approx(10.0 / 1050.0 * 100.0)
    assert agg.fees_pct == pytest.approx(2.0 / 1050.0 * 100.0)


async def test_pnl_summary_equity_is_none_when_capital_missing(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    """Default fixture: no config files wired - equity falls back to None."""
    base = datetime.now(UTC) - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="t1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="1.00",
    )
    interactor = GetPnLSummaryInteractor(trades_reader, initial_capital_reader)
    agg = await interactor.execute(TEST_MODE, period="30d")
    assert agg.equity_usd is None
    assert agg.realized_pnl_pct is None


async def test_open_positions_aggregate_includes_equity(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
    trades_reader: TradesReader,
    tmp_path: Path,
) -> None:
    base = datetime.now(UTC) - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="closed",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base - timedelta(days=1),
        closed_at=base,
        realized_pnl_usd="25.00",
    )
    await insert_position(
        session_factory,
        id="open1",
        symbol="ETH",
        state="open",
        long_exchange="x",
        short_exchange="y",
    )

    config = _write_capital_config(tmp_path / "config.json", 500.0)
    capital_reader = InitialCapitalReader({TEST_MODE: config})

    interactor = GetOpenPositionsInteractor(positions_reader, trades_reader, capital_reader)
    agg = await interactor.execute(TEST_MODE)
    assert agg.equity_usd == pytest.approx(525.0)
    assert len(agg.items) == 1


async def test_compute_equity_unit() -> None:
    assert compute_equity(initial_capital=100.0, realized_pnl_until=25.0) == 125.0
    assert compute_equity(initial_capital=None, realized_pnl_until=25.0) is None


async def test_safe_pct_unit() -> None:
    assert safe_pct(50.0, 100.0) == 50.0
    assert safe_pct(50.0, None) is None
    assert safe_pct(50.0, 0) is None


async def test_initial_capital_reader_handles_malformed_config(tmp_path: Path) -> None:
    bad = tmp_path / "broken.json"
    bad.write_text("not json {")
    reader = InitialCapitalReader({TEST_MODE: bad})
    assert reader.for_mode(TEST_MODE) is None


async def test_initial_capital_reader_ignores_non_positive_values(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(orjson.dumps({"initial_capital": 0}))
    reader = InitialCapitalReader({TEST_MODE: path})
    assert reader.for_mode(TEST_MODE) is None


async def test_list_trades_returns_equity_at_request_time(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    tmp_path: Path,
) -> None:
    """`/trades` carries the same `equity_usd` as `/pnl/summary` so the Trades partial doesn't have to
    round-trip `/positions/open` just to render per-row '% of equity'.
    """
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    base = anchor - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="t1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="50.00",
    )
    config = _write_capital_config(tmp_path / "config.json", 1000.0)
    capital_reader = InitialCapitalReader({TEST_MODE: config})

    page = await ListTradesInteractor(trades_reader, capital_reader).execute(
        TEST_MODE, since=base - timedelta(hours=1), now=anchor
    )
    assert page.equity_usd == pytest.approx(1050.0)
    assert len(page.items) == 1


async def test_list_trades_equity_is_none_without_capital(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    base = datetime.now(UTC) - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="t1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    page = await ListTradesInteractor(trades_reader, initial_capital_reader).execute(
        TEST_MODE, since=base - timedelta(hours=1)
    )
    assert page.equity_usd is None


async def test_pnl_daily_per_item_equity_walks_with_realized(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    tmp_path: Path,
) -> None:
    """Per-day equity is the running ``initial_capital + realized_until_day_end``, so early days carry
    a smaller denominator than the final day.
    """
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    # Two trades on consecutive days within a 7d window.
    day_minus_2 = anchor - timedelta(days=2)
    day_minus_1 = anchor - timedelta(days=1)
    await insert_trade(
        session_factory,
        position_id="d2",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=day_minus_2 - timedelta(hours=1),
        closed_at=day_minus_2,
        realized_pnl_usd="10.00",
    )
    await insert_trade(
        session_factory,
        position_id="d1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=day_minus_1 - timedelta(hours=1),
        closed_at=day_minus_1,
        realized_pnl_usd="5.00",
    )

    config = _write_capital_config(tmp_path / "config.json", 1000.0)
    capital_reader = InitialCapitalReader({TEST_MODE: config})
    result = await GetPnLDailyInteractor(trades_reader, capital_reader).execute(TEST_MODE, period="7d", now=anchor)

    by_date = {i.date: i for i in result.items}
    # Day before any trade closed: equity == initial_capital.
    pre = by_date[(anchor - timedelta(days=3)).date()]
    assert pre.equity_usd == pytest.approx(1000.0)
    # Day of first close (+10) -> 1010.
    assert by_date[day_minus_2.date()].equity_usd == pytest.approx(1010.0)
    # Day of second close (+5) -> 1015.
    assert by_date[day_minus_1.date()].equity_usd == pytest.approx(1015.0)
    # Anchor day: no trades, equity stays at last running value.
    assert by_date[anchor.date()].equity_usd == pytest.approx(1015.0)


async def test_pnl_daily_equity_anchors_at_since_not_start_of_day(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    tmp_path: Path,
) -> None:
    """If a trade closed on the first day of the period *before* ``since``'s time-of-day, it must not
    appear in items but MUST contribute to the running equity baseline.
    """
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    pre_period = datetime(2026, 4, 29, 9, 0, tzinfo=UTC)
    await insert_trade(
        session_factory,
        position_id="pre",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=pre_period - timedelta(hours=1),
        closed_at=pre_period,
        realized_pnl_usd="20.00",
    )
    config = _write_capital_config(tmp_path / "config.json", 1000.0)
    capital_reader = InitialCapitalReader({TEST_MODE: config})

    result = await GetPnLDailyInteractor(trades_reader, capital_reader).execute(TEST_MODE, period="7d", now=anchor)

    # Equity baseline already reflects the pre-period trade - every day shows
    # the same 1020 (no trades within the window).
    assert all(i.equity_usd == pytest.approx(1020.0) for i in result.items)


async def test_pnl_daily_equity_is_none_without_capital(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
    initial_capital_reader: InitialCapitalReader,
) -> None:
    anchor = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)
    base = anchor - timedelta(days=1)
    await insert_trade(
        session_factory,
        position_id="t",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base - timedelta(hours=1),
        closed_at=base,
        realized_pnl_usd="3.00",
    )
    result = await GetPnLDailyInteractor(trades_reader, initial_capital_reader).execute(
        TEST_MODE, period="7d", now=anchor
    )
    assert all(i.equity_usd is None for i in result.items)
