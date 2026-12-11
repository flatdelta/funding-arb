"""Tests for HistoricalPrices.is_stale and the stale-price filter wiring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backtester.config import build_backtest_config
from backtester.data.historical_data import HistoricalPrices
from backtester.domain.config import StaleFilterConfig
from bot.domain.value_objects.symbol import Exchange, Symbol


SYM = Symbol("DAMUSDT")
EX = Exchange("aster")


def _make_prices(rows: list[tuple[datetime, str]]) -> HistoricalPrices:
    """Build a HistoricalPrices with the given (ts, price_str) sequence."""
    hp = HistoricalPrices()
    series = [(ts, Decimal(p)) for ts, p in rows]
    series.sort(key=lambda x: x[0])
    hp._data[(SYM, EX)] = series  # type: ignore[attr-defined]
    hp._ts_index[(SYM, EX)] = [t for t, _ in series]  # type: ignore[attr-defined]
    return hp


def _hourly(start: datetime, n: int, prices: list[str]) -> list[tuple[datetime, str]]:
    """Generate n hourly samples cycling through `prices`."""
    return [(start + timedelta(hours=i), prices[i % len(prices)]) for i in range(n)]


def test_is_stale_constant_price_long_freeze() -> None:
    """A flat 10-hour series is stale at the default threshold."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    rows = _hourly(start, 10, ["100"])
    hp = _make_prices(rows)
    now = start + timedelta(hours=9)
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now) is True


def test_is_stale_short_freeze_below_threshold() -> None:
    """A 2-hour tail freeze is fresh at the default 3h threshold."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    # 0..2 varied, then 2 hours frozen at 100
    rows = [
        (start + timedelta(hours=0), Decimal("99")),
        (start + timedelta(hours=1), Decimal("99.5")),
        (start + timedelta(hours=2), Decimal("100")),
        (start + timedelta(hours=3), Decimal("100")),
        (start + timedelta(hours=4), Decimal("100")),
    ]
    hp = HistoricalPrices()
    hp._data[(SYM, EX)] = rows  # type: ignore[attr-defined]
    hp._ts_index[(SYM, EX)] = [t for t, _ in rows]  # type: ignore[attr-defined]
    now = start + timedelta(hours=4)
    # tail: 100 from h2 to h4 = 2h. min_freeze_hours=3 -> not stale.
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now, min_freeze_hours=3) is False
    # min_freeze_hours=2 -> stale (>= threshold).
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now, min_freeze_hours=2) is True


def test_is_stale_dam_like_pattern() -> None:
    """Reproduces the DAMUSDT Apr 28 11:45 pattern: varied for several hours, then 4h flat tail."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    varied = [
        (start + timedelta(hours=i), Decimal(p)) for i, p in enumerate(["0.05", "0.052", "0.0541", "0.05555", "0.05"])
    ]
    frozen = [(start + timedelta(hours=5 + i), Decimal("0.04806")) for i in range(5)]
    hp = HistoricalPrices()
    rows = varied + frozen
    hp._data[(SYM, EX)] = rows  # type: ignore[attr-defined]
    hp._ts_index[(SYM, EX)] = [t for t, _ in rows]  # type: ignore[attr-defined]
    now = start + timedelta(hours=9)  # at the end of the frozen tail
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now, min_freeze_hours=3) is True


def test_is_stale_returns_true_for_missing_series() -> None:
    hp = HistoricalPrices()
    now = datetime(2026, 4, 28, 12, tzinfo=UTC)
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now) is True


def test_is_stale_returns_true_when_too_few_samples() -> None:
    """Only one sample in the lookback window is treated as stale."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    rows = [(start + timedelta(hours=23), Decimal("100"))]
    hp = HistoricalPrices()
    hp._data[(SYM, EX)] = rows  # type: ignore[attr-defined]
    hp._ts_index[(SYM, EX)] = [t for t, _ in rows]  # type: ignore[attr-defined]
    now = start + timedelta(hours=23, minutes=30)
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now) is True


def test_is_stale_lookback_bounds_scan() -> None:
    """A long-frozen tail capped by lookback_hours still reads stale."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    rows = _hourly(start, 30, ["100"])
    hp = _make_prices(rows)
    now = start + timedelta(hours=29)
    # Lookback window is fully frozen -> stale.
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now, lookback_hours=12) is True


def test_is_stale_recent_change_resets_freeze() -> None:
    """A price change in the last hour clears staleness regardless of history."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    rows = [
        *_hourly(start, 10, ["100"]),
        (start + timedelta(hours=10), Decimal("100")),
        (start + timedelta(hours=11), Decimal("101")),
    ]
    hp = _make_prices(rows)
    now = start + timedelta(hours=11)
    # Latest sample differs from previous -> freeze tail = 0.
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now, min_freeze_hours=3) is False


def test_build_backtest_config_defaults_stale_filter_enabled() -> None:
    raw = {"trading_dex": ["aster"], "trading_cex": ["binance"]}
    cfg = build_backtest_config(raw, days=7, now=datetime(2026, 4, 30, tzinfo=UTC))
    assert cfg.stale_filter == StaleFilterConfig(enabled=True, min_freeze_hours=3, lookback_hours=24)


def test_build_backtest_config_parses_stale_filter_block() -> None:
    raw = {
        "trading_dex": ["aster"],
        "trading_cex": ["binance"],
        "stale_filter": {"enabled": False, "min_freeze_hours": 6, "lookback_hours": 12},
    }
    cfg = build_backtest_config(raw, days=7, now=datetime(2026, 4, 30, tzinfo=UTC))
    assert cfg.stale_filter == StaleFilterConfig(enabled=False, min_freeze_hours=6, lookback_hours=12)


@pytest.mark.parametrize("samples_in_window", [0, 1])
def test_is_stale_returns_true_for_zero_or_one_in_window(samples_in_window: int) -> None:
    """Boundary check: an empty or single-sample window always reads stale."""
    start = datetime(2026, 4, 28, 0, tzinfo=UTC)
    rows = _hourly(start, samples_in_window, ["100"])
    hp = _make_prices(rows) if rows else HistoricalPrices()
    now = start + timedelta(hours=2)
    assert hp.is_stale(symbol=SYM, exchange=EX, at=now) is True
