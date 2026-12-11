"""Tests for PrecomputedSpreads - alignment, windowing, prefix sums."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from backtester.engine.spread_cache import PrecomputedSpreads
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
BTC = Symbol("BTCUSDT")


class _FakeIntervalProvider:
    """Minimal FundingIntervalProvider double for rate-repo tests."""

    def __init__(self, overrides: dict[str, int] | None = None) -> None:
        self._overrides = overrides or {}

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        return self._overrides.get(f"{symbol}:{exchange}", 8)

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        key = f"{symbol}:{exchange}"
        if key in self._overrides:
            return self._overrides[key]
        return None  # cold cache - repo will use its own fallback


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=ASTER,
        short_exchange=BINANCE,
        dex_side=ExchangeKind.DEX,
    )


def _write_parquet(
    root: Path,
    rows: list[tuple[datetime, str, str, str, str]],
) -> Path:
    """rows: (ts, symbol, exchange, rate, rate_8h)"""
    records = [
        FundingRateRecord(
            timestamp=ts,
            symbol=sym,
            exchange=exch,
            rate=float(rate),
            rate_8h=float(rate_8h),
            interval_hours=1 if exch == "aster" else 8,
        )
        for ts, sym, exch, rate, rate_8h in rows
    ]
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_funding_rates(records)
    return root / FUNDING_RATES_DIRNAME


def _make_repo(funding_path: Path, overrides: dict[str, int] | None = None) -> ParquetRateRepository:
    return ParquetRateRepository(
        funding_path=funding_path,
        interval_provider=_FakeIntervalProvider(overrides),
    )


@pytest.mark.asyncio
async def test_build_creates_one_entry_per_valid_combo(tmp_path: Path) -> None:
    """Both legs have data -> one aligned combo in cache."""
    rows = []
    for h in range(48):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    count = await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=48),
        lookback_days=14,
    )
    assert count == 1
    assert cache.pairs_count() == 1
    assert cache.has(BTC, _pair())


@pytest.mark.asyncio
async def test_build_skips_combo_with_missing_leg(tmp_path: Path) -> None:
    """Only one leg has data -> combo dropped silently."""
    rows = []
    for h in range(48):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        # No binance rows for BTCUSDT
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    count = await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=48),
    )
    assert count == 0
    assert not cache.has(BTC, _pair())


@pytest.mark.asyncio
async def test_query_returns_correct_avg_spread(tmp_path: Path) -> None:
    """spread = short - long = 0.00010 - 0.00002 = 0.00008/h."""
    rows = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=72),
    )

    stats = cache.query(symbol=BTC, pair=_pair(), now=T0 + timedelta(hours=72))
    assert stats is not None
    # avg_spread = 0.00008/h -> APR fraction ~ 0.70
    apr_pct = float(stats.avg_spread_apr_3d.fraction)
    assert 0.68 < apr_pct < 0.72, f"Expected APR ~0.70, got {apr_pct}"


@pytest.mark.asyncio
async def test_query_stability_is_fully_positive(tmp_path: Path) -> None:
    """Constant positive spread -> stability_3d = 1.0."""
    rows = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=72),
    )

    stats = cache.query(symbol=BTC, pair=_pair(), now=T0 + timedelta(hours=72))
    assert stats is not None
    assert stats.stability_3d.fraction == Decimal(1)


@pytest.mark.asyncio
async def test_query_returns_none_with_too_few_samples(tmp_path: Path) -> None:
    """Window with <3 samples -> None (can't form stats)."""
    rows = []
    # Only 2 samples in entire dataset
    for h in range(2):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=2),
    )
    # Build drops combos with < 3 aligned samples
    assert cache.pairs_count() == 0


@pytest.mark.asyncio
async def test_query_window_shrinks_near_start(tmp_path: Path) -> None:
    """Ask about a time close to the first sample - 3d window extends before the first sample."""
    rows = []
    for h in range(24):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=24),
    )

    # Query at T0+10h -> 3d window is (T0-62h, T0+10h], but only ~10 samples
    # exist
    stats = cache.query(symbol=BTC, pair=_pair(), now=T0 + timedelta(hours=10))
    assert stats is not None
    assert stats.total_samples > 0


@pytest.mark.asyncio
async def test_query_latest_rates_reflect_most_recent_sample(tmp_path: Path) -> None:
    """latest_long/short_hourly should match repo's latest sample for each leg."""
    rows = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        # Aster normalizes via rate_8h / 8, so vary rate_8h (not rate) to make
        # the hourly rate change over time.
        long_hourly_target = Decimal("0.00001") + Decimal(h) * Decimal("0.0000001")
        long_rate_8h = long_hourly_target * Decimal(8)
        rows.append((ts, "BTCUSDT", "aster", str(long_hourly_target), str(long_rate_8h)))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=72),
    )

    stats = cache.query(symbol=BTC, pair=_pair(), now=T0 + timedelta(hours=72))
    assert stats is not None

    long_series = await repo.get_series(
        symbol=BTC,
        exchange=ASTER,
        until=T0 + timedelta(hours=72),
        lookback_days=7,
    )
    short_series = await repo.get_series(
        symbol=BTC,
        exchange=BINANCE,
        until=T0 + timedelta(hours=72),
        lookback_days=7,
    )
    assert stats.latest_long_hourly == long_series.samples[-1].rate.hourly
    assert stats.latest_short_hourly == short_series.samples[-1].rate.hourly


@pytest.mark.asyncio
async def test_query_stability_fifty_fifty(tmp_path: Path) -> None:
    """Alternating positive/negative spreads -> stability_3d ~ 0.5."""
    rows = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        # Alternate: even hours spread > 0, odd hours spread < 0
        if h % 2 == 0:
            rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
            rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
        else:
            rows.append((ts, "BTCUSDT", "aster", "0.00020", "0.00160"))
            rows.append((ts, "BTCUSDT", "binance", "0.00002", "0.00016"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=72),
    )

    stats = cache.query(symbol=BTC, pair=_pair(), now=T0 + timedelta(hours=72))
    assert stats is not None
    # Roughly 0.5 - odd hours are negative, even are positive
    stab = float(stats.stability_3d.fraction)
    assert 0.45 < stab < 0.55, f"Expected ~0.5, got {stab}"


@pytest.mark.asyncio
async def test_query_returns_none_for_unknown_combo(tmp_path: Path) -> None:
    """Unknown (symbol, pair) -> None."""
    rows = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        rows.append((ts, "BTCUSDT", "aster", "0.00002", "0.00016"))
        rows.append((ts, "BTCUSDT", "binance", "0.00010", "0.00080"))
    funding_path = _write_parquet(tmp_path, rows)

    repo = _make_repo(funding_path)
    cache = PrecomputedSpreads()
    await cache.build(
        symbols=[BTC],
        pairs=[_pair()],
        rate_repo=repo,
        until=T0 + timedelta(hours=72),
    )

    # Query an unknown symbol
    stats = cache.query(symbol=Symbol("UNKNOWN"), pair=_pair(), now=T0 + timedelta(hours=72))
    assert stats is None
