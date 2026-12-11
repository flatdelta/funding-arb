from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.volatility.null_volatility_checker import NullVolatilityChecker
from bot.infrastructure.volatility.parquet_volatility_checker import (
    ParquetVolatilityChecker,
    VolatilityThresholds,
    _annualized_vol,
)
from data_daemon.domain.models import PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import PRICES_HOURLY_DIRNAME


def _recent_hourly_ts(n: int) -> list[datetime]:
    """Return ``n`` UTC timestamps spaced 1h apart, ending at ``now - 1h``."""
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    return [end - timedelta(hours=n - 1 - i) for i in range(n)]


def _write_parquet(root: Path, records: list[PriceRecord]) -> Path:
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_prices(records)
    return root / PRICES_HOURLY_DIRNAME


def _noisy_crash(start: float, n: int, seed: int = 0) -> list[float]:
    """Generate a noisy crash series (high variance, not smooth decay)."""
    rng = random.Random(seed)
    prices = [start]
    for _ in range(n - 1):
        ret = rng.gauss(-0.06, 0.12)
        prices.append(max(prices[-1] * math.exp(ret), 0.001))
    return prices


# Pure computation tests


class TestAnnualizedVol:
    def test_constant_prices_zero_vol(self) -> None:
        prices = [100.0] * 20
        vol = _annualized_vol(prices)
        assert vol is not None
        assert vol == pytest.approx(0.0, abs=1e-10)

    def test_known_volatility(self) -> None:
        random.seed(42)
        prices = [100.0]
        for _ in range(200):
            ret = random.gauss(0, 0.01)
            prices.append(prices[-1] * math.exp(ret))
        vol = _annualized_vol(prices)
        assert vol is not None
        assert 0.7 < vol < 1.2

    def test_too_few_prices_returns_none(self) -> None:
        assert _annualized_vol([100.0]) is None
        assert _annualized_vol([]) is None

    def test_below_min_observations(self) -> None:
        assert _annualized_vol([100.0, 101.0, 99.0, 100.5, 100.2]) is None

    def test_zero_price_in_series_skipped(self) -> None:
        prices = [100.0, 0.0, 100.0] + [100.0] * 20
        vol = _annualized_vol(prices)
        assert vol is not None

    def test_extreme_move_high_vol(self) -> None:
        random.seed(99)
        prices = [5.0]
        for _ in range(49):
            ret = random.gauss(-0.08, 0.15)
            prices.append(max(prices[-1] * math.exp(ret), 0.001))
        vol = _annualized_vol(prices)
        assert vol is not None
        assert vol > 10.0


# Parquet-based checker tests


class TestParquetVolatilityChecker:
    def _make_checker(
        self,
        prices_path: Path,
        *,
        max_vol: float = 5.0,
        window_hours: int = 168,
        blocking: bool = True,
    ) -> ParquetVolatilityChecker:
        return ParquetVolatilityChecker(
            prices_path=prices_path,
            thresholds=VolatilityThresholds(
                max_annualized_vol=max_vol,
                window_hours=window_hours,
            ),
            blocking=blocking,
        )

    @pytest.mark.asyncio
    async def test_stable_symbol_passes(self, tmp_path: Path) -> None:
        timestamps = _recent_hourly_ts(50)
        records = [PriceRecord(timestamp=t, symbol="BTCUSDT", exchange="binance", price=84500.0) for t in timestamps]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, max_vol=5.0, blocking=True)
        assert await checker.check(symbol=Symbol("BTCUSDT")) is True

    @pytest.mark.asyncio
    async def test_volatile_symbol_blocked(self, tmp_path: Path) -> None:
        prices = _noisy_crash(5.0, 50, seed=42)
        timestamps = _recent_hourly_ts(len(prices))
        records = [
            PriceRecord(timestamp=t, symbol="SIRENUSDT", exchange="binance", price=p)
            for t, p in zip(timestamps, prices, strict=True)
        ]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, max_vol=5.0, blocking=True)
        assert await checker.check(symbol=Symbol("SIRENUSDT")) is False

    @pytest.mark.asyncio
    async def test_shadow_mode_always_passes(self, tmp_path: Path) -> None:
        prices = _noisy_crash(5.0, 50, seed=42)
        timestamps = _recent_hourly_ts(len(prices))
        records = [
            PriceRecord(timestamp=t, symbol="SIRENUSDT", exchange="binance", price=p)
            for t, p in zip(timestamps, prices, strict=True)
        ]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, max_vol=5.0, blocking=False)
        assert await checker.check(symbol=Symbol("SIRENUSDT")) is True

    @pytest.mark.asyncio
    async def test_unknown_symbol_passes(self, tmp_path: Path) -> None:
        timestamps = _recent_hourly_ts(24)
        records = [PriceRecord(timestamp=t, symbol="BTCUSDT", exchange="binance", price=84500.0) for t in timestamps]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, blocking=True)
        assert await checker.check(symbol=Symbol("DOESNOTEXIST")) is True

    @pytest.mark.asyncio
    async def test_missing_dataset_passes(self, tmp_path: Path) -> None:
        checker = self._make_checker(tmp_path / "nonexistent", blocking=True)
        assert await checker.check(symbol=Symbol("BTCUSDT")) is True

    @pytest.mark.asyncio
    async def test_auto_refresh_on_new_fragment(self, tmp_path: Path) -> None:
        """New parquet fragment triggers a background recompute."""
        timestamps = _recent_hourly_ts(50)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=100.0) for t in timestamps]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, max_vol=5.0, blocking=True)
        assert await checker.check(symbol=Symbol("XUSDT")) is True

        # Daemon writes a noisy crash fragment - same hours, late samples win.
        crash_prices = _noisy_crash(100.0, 50, seed=77)
        ts_crash = _recent_hourly_ts(len(crash_prices))
        crash_records = [
            PriceRecord(timestamp=t + timedelta(minutes=30), symbol="XUSDT", exchange="binance", price=p)
            for t, p in zip(ts_crash, crash_prices, strict=True)
        ]
        # Append-only fragment via writer.
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_prices(crash_records)
        # Stale-serve: previous window answers while the refresh is in flight.
        assert await checker.check(symbol=Symbol("XUSDT")) is True
        await checker.wait_for_refresh()
        assert await checker.check(symbol=Symbol("XUSDT")) is False

    @pytest.mark.asyncio
    async def test_background_refresh_runs_once_per_fragment_set(self, tmp_path: Path) -> None:
        """Repeated checks during an in-flight refresh don't stack tasks."""
        timestamps = _recent_hourly_ts(50)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=100.0) for t in timestamps]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path, max_vol=5.0, blocking=True)
        assert await checker.check(symbol=Symbol("XUSDT")) is True

        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_prices(
            [
                PriceRecord(timestamp=t + timedelta(minutes=30), symbol="XUSDT", exchange="binance", price=100.0)
                for t in timestamps
            ]
        )
        await checker.check(symbol=Symbol("XUSDT"))
        first_task = checker._refresh_task
        await checker.check(symbol=Symbol("XUSDT"))
        assert checker._refresh_task is first_task
        await checker.wait_for_refresh()

    @pytest.mark.asyncio
    async def test_configurable_threshold(self, tmp_path: Path) -> None:
        random.seed(123)
        timestamps = _recent_hourly_ts(50)
        price = 100.0
        records: list[PriceRecord] = []
        for t in timestamps:
            records.append(PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=price))
            price *= math.exp(random.gauss(0, 0.02))
        prices_path = _write_parquet(tmp_path, records)
        checker_high = self._make_checker(prices_path, max_vol=5.0, blocking=True)
        assert await checker_high.check(symbol=Symbol("XUSDT")) is True
        checker_low = self._make_checker(prices_path, max_vol=0.5, blocking=True)
        assert await checker_low.check(symbol=Symbol("XUSDT")) is False


# Null implementation


class TestNullVolatilityChecker:
    @pytest.mark.asyncio
    async def test_always_passes(self) -> None:
        checker = NullVolatilityChecker()
        assert await checker.check(symbol=Symbol("ANYTHING")) is True


class TestBackgroundRefreshFailure:
    def _make_checker(self, prices_path: Path) -> ParquetVolatilityChecker:
        return ParquetVolatilityChecker(
            prices_path=prices_path,
            thresholds=VolatilityThresholds(max_annualized_vol=5.0, window_hours=168),
            blocking=True,
        )

    @pytest.mark.asyncio
    async def test_wait_for_refresh_noop_without_task(self, tmp_path: Path) -> None:
        checker = self._make_checker(tmp_path / "nonexistent")
        await checker.wait_for_refresh()  # no in-flight refresh - must not raise

    @pytest.mark.asyncio
    async def test_failed_background_refresh_is_consumed_and_retried(self, tmp_path: Path) -> None:
        import asyncio

        timestamps = _recent_hourly_ts(50)
        records = [PriceRecord(timestamp=t, symbol="XUSDT", exchange="binance", price=100.0) for t in timestamps]
        prices_path = _write_parquet(tmp_path, records)
        checker = self._make_checker(prices_path)
        assert await checker.check(symbol=Symbol("XUSDT")) is True  # cold load

        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_prices(
            [
                PriceRecord(timestamp=t + timedelta(minutes=30), symbol="XUSDT", exchange="binance", price=100.0)
                for t in timestamps
            ]
        )

        orig_refresh = checker._refresh

        def boom(files, cutoff):
            raise RuntimeError("corrupt partition")

        checker._refresh = boom
        await checker.check(symbol=Symbol("XUSDT"))  # spawns the failing background task
        with pytest.raises(RuntimeError):
            await checker.wait_for_refresh()
        await asyncio.sleep(0)  # let the done-callback consume + log the failure

        # _seen_files was not advanced -> the next check retries with the real
        # refresh and succeeds.
        checker._refresh = orig_refresh
        await checker.check(symbol=Symbol("XUSDT"))
        await checker.wait_for_refresh()
        assert await checker.check(symbol=Symbol("XUSDT")) is True
