"""Data path parity test: RatePersistenceService vs PrecomputedSpreads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from backtester.engine.spread_cache import FastRateStats, PrecomputedSpreads
from bot.domain.services.rate_persistence import RatePersistenceService, RateStatistics
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


# Constants

NOW = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
BTC = Symbol("BTCUSDT")
PAIR = ExchangePair(
    long_exchange=ASTER,
    short_exchange=BINANCE,
    dex_side=ExchangeKind.DEX,
)


# Fake interval provider


class _FakeIntervalProvider:
    """Returns 1h for everything - matches the hourly rates we write."""

    def __init__(self) -> None:
        self._overrides: dict[str, int] = {}

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        return self._overrides.get(f"{symbol}:{exchange}", 1)

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        return 1


# Parquet data generator


def _write_synthetic_parquet(
    root: Path,
    *,
    symbol: str = "BTCUSDT",
    anchor: datetime = NOW,
    n_hours: int = 7 * 24,  # 7 days
    aster_hourly: Decimal = Decimal("0.00002"),
    binance_hourly: Decimal = Decimal("0.0001"),
    decay_region_hours: int = 3,
) -> Path:
    """Write a synthetic funding_rates parquet dataset."""
    records: list[FundingRateRecord] = []

    for i in range(n_hours, 0, -1):
        ts = anchor - timedelta(hours=i)

        # Aster (long side) - constant
        records.append(
            FundingRateRecord(
                timestamp=ts,
                symbol=symbol,
                exchange="aster",
                rate=float(aster_hourly),
                rate_8h=float(aster_hourly * 8),
                interval_hours=1,
            )
        )

        # Binance (short side) - constant with decay region
        if i <= decay_region_hours:
            # Linear decay: at i=decay_region_hours -> full rate, at i=1 -> half
            frac = Decimal(i) / Decimal(decay_region_hours)
            rate = binance_hourly * (Decimal("0.5") + Decimal("0.5") * frac)
        else:
            rate = binance_hourly

        records.append(
            FundingRateRecord(
                timestamp=ts,
                symbol=symbol,
                exchange="binance",
                rate=float(rate),
                rate_8h=float(rate * 8),
                interval_hours=1,
            )
        )

    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_funding_rates(records)
    return root / FUNDING_RATES_DIRNAME


# Helpers to run both paths


async def _run_bot_path(repo: ParquetRateRepository) -> RateStatistics:
    """Bot path: get_series -> RatePersistenceService.compute()."""
    long_series = await repo.get_series(
        symbol=BTC,
        exchange=ASTER,
        until=NOW,
        lookback_days=7,
    )
    short_series = await repo.get_series(
        symbol=BTC,
        exchange=BINANCE,
        until=NOW,
        lookback_days=7,
    )
    service = RatePersistenceService()
    result = service.compute(long_series=long_series, short_series=short_series, now=NOW)
    assert result is not None, "RatePersistenceService returned None - not enough data?"
    return result


async def _run_backtester_path(repo: ParquetRateRepository) -> FastRateStats:
    """Backtester path: PrecomputedSpreads.build() + .query()."""
    cache = PrecomputedSpreads()
    count = await cache.build(
        symbols=[BTC],
        pairs=[PAIR],
        rate_repo=repo,
        until=NOW,
        lookback_days=7,
    )
    assert count > 0, "PrecomputedSpreads.build() returned 0 combos"
    result = cache.query(symbol=BTC, pair=PAIR, now=NOW)
    assert result is not None, "PrecomputedSpreads.query() returned None"
    return result


# Tests


class TestDataPathParity:
    """Both paths must produce identical statistics from identical data."""

    @staticmethod
    async def _setup(tmp_path: Path) -> tuple[RateStatistics, FastRateStats]:
        funding_path = _write_synthetic_parquet(tmp_path)
        repo = ParquetRateRepository(
            funding_path=funding_path,
            interval_provider=_FakeIntervalProvider(),
        )
        bot_result = await _run_bot_path(repo)
        bt_result = await _run_backtester_path(repo)
        return bot_result, bt_result

    @pytest.mark.asyncio
    async def test_avg_spread_apr_3d(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.avg_spread_apr_3d.fraction == pytest.approx(
            bt.avg_spread_apr_3d.fraction,
            rel=Decimal("1e-10"),
        )

    @pytest.mark.asyncio
    async def test_avg_spread_apr_7d(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.avg_spread_apr_7d.fraction == pytest.approx(
            bt.avg_spread_apr_7d.fraction,
            rel=Decimal("1e-10"),
        )

    @pytest.mark.asyncio
    async def test_stability_3d(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.stability_3d.fraction == bt.stability_3d.fraction

    @pytest.mark.asyncio
    async def test_stability_7d(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.stability_7d.fraction == bt.stability_7d.fraction

    @pytest.mark.asyncio
    async def test_streak_hours(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.streak_hours == pytest.approx(bt.streak_hours, rel=Decimal("1e-6"))

    @pytest.mark.asyncio
    async def test_max_negative_streak_h(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.max_negative_streak_h == pytest.approx(
            bt.max_negative_streak_h,
            rel=Decimal("1e-6"),
        )

    @pytest.mark.asyncio
    async def test_spread_decay_4h(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.spread_decay_4h.fraction == pytest.approx(
            bt.spread_decay_4h.fraction,
            abs=Decimal("0.01"),
        )

    @pytest.mark.asyncio
    async def test_data_hours(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.data_hours == pytest.approx(bt.data_hours, rel=Decimal("1e-6"))

    @pytest.mark.asyncio
    async def test_total_samples_known_divergence(self, tmp_path: Path) -> None:
        """KNOWN: bot counts 7d samples, backtester counts 3d samples."""
        bot, bt = await self._setup(tmp_path)
        assert bot.total_samples > bt.total_samples
        assert bt.total_samples > 0


class TestDataPathParityConstantRates:
    """Simpler case: no decay, perfectly constant rates."""

    @staticmethod
    async def _setup(tmp_path: Path) -> tuple[RateStatistics, FastRateStats]:
        funding_path = _write_synthetic_parquet(tmp_path, decay_region_hours=0)
        repo = ParquetRateRepository(
            funding_path=funding_path,
            interval_provider=_FakeIntervalProvider(),
        )
        bot_result = await _run_bot_path(repo)
        bt_result = await _run_backtester_path(repo)
        return bot_result, bt_result

    @pytest.mark.asyncio
    async def test_stability_is_one(self, tmp_path: Path) -> None:
        """With constant positive spread, stability should be 1.0 for both."""
        bot, bt = await self._setup(tmp_path)
        assert bot.stability_3d.fraction == Decimal(1)
        assert bt.stability_3d.fraction == Decimal(1)

    @pytest.mark.asyncio
    async def test_decay_is_zero(self, tmp_path: Path) -> None:
        """With constant rates, spread doesn't decay -> decay = 0."""
        bot, bt = await self._setup(tmp_path)
        assert bot.spread_decay_4h.fraction == Decimal(0)
        assert bt.spread_decay_4h.fraction == Decimal(0)

    @pytest.mark.asyncio
    async def test_apr_exact_match(self, tmp_path: Path) -> None:
        """With constant rates, APR should match exactly."""
        bot, bt = await self._setup(tmp_path)
        assert bot.avg_spread_apr_3d.fraction == bt.avg_spread_apr_3d.fraction
        assert bot.avg_spread_apr_7d.fraction == bt.avg_spread_apr_7d.fraction

    @pytest.mark.asyncio
    async def test_max_negative_streak_zero(self, tmp_path: Path) -> None:
        """No negative spreads => max negative streak = 0."""
        bot, bt = await self._setup(tmp_path)
        assert bot.max_negative_streak_h == Decimal(0)
        assert bt.max_negative_streak_h == Decimal(0)


class TestDataPathParityMixedSpreads:
    """Rates that alternate between positive and negative spread."""

    @staticmethod
    async def _setup(tmp_path: Path) -> tuple[RateStatistics, FastRateStats]:
        funding_path = _write_synthetic_parquet(
            tmp_path,
            aster_hourly=Decimal("0.00008"),
            binance_hourly=Decimal("0.00005"),
            decay_region_hours=0,
        )
        repo = ParquetRateRepository(
            funding_path=funding_path,
            interval_provider=_FakeIntervalProvider(),
        )
        bot_result = await _run_bot_path(repo)
        bt_result = await _run_backtester_path(repo)
        return bot_result, bt_result

    @pytest.mark.asyncio
    async def test_negative_spread_stability_zero(self, tmp_path: Path) -> None:
        """All negative spread => stability = 0."""
        bot, bt = await self._setup(tmp_path)
        assert bot.stability_3d.fraction == Decimal(0)
        assert bt.stability_3d.fraction == Decimal(0)

    @pytest.mark.asyncio
    async def test_streak_zero_when_all_negative(self, tmp_path: Path) -> None:
        """No positive trailing streak when all spreads are negative."""
        bot, bt = await self._setup(tmp_path)
        assert bot.streak_hours == Decimal(0)
        assert bt.streak_hours == Decimal(0)

    @pytest.mark.asyncio
    async def test_apr_matches(self, tmp_path: Path) -> None:
        bot, bt = await self._setup(tmp_path)
        assert bot.avg_spread_apr_3d.fraction == pytest.approx(
            bt.avg_spread_apr_3d.fraction,
            rel=Decimal("1e-10"),
        )
