"""Smoke + round-trip tests for the parquet writer/readers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.liquidity.parquet_liquidity_checker import (
    LiquidityThresholds,
    ParquetLiquidityChecker,
)
from bot.infrastructure.market_data.parquet_rate_repository import (
    ParquetRateRepository,
)
from bot.infrastructure.sizing.parquet_basis_range_reader import (
    ParquetBasisRangeReader,
)
from bot.infrastructure.volatility.parquet_volatility_checker import (
    ParquetVolatilityChecker,
    VolatilityThresholds,
)
from data_daemon.domain.models import (
    FundingRateRecord,
    LiquidityRecord,
    PriceRecord,
)
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import (
    FUNDING_RATES_DIRNAME,
    FUNDING_RATES_PYARROW_SCHEMA,
    LIQUIDITY_DIRNAME,
    LIQUIDITY_PYARROW_SCHEMA,
    PRICES_HOURLY_DIRNAME,
    PRICES_HOURLY_PYARROW_SCHEMA,
)


_TS = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)


class _StubIntervalProvider:
    """Minimal FundingIntervalProvider stand-in for the rate repo tests."""

    def get_cached_or_none(self, symbol: object, exchange: object) -> int | None:
        return None


# Writer round-trip: parquet on disk matches the schema


class TestWriterRoundTrip:
    def test_funding_rates_partition_layout(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        records = [
            FundingRateRecord(
                timestamp=_TS,
                symbol="BTCUSDT",
                exchange="binance",
                rate=0.0001,
                rate_8h=0.0008,
                interval_hours=8,
                predicted_rate=None,
            ),
            FundingRateRecord(
                timestamp=_TS,
                symbol="ETHUSDT",
                exchange="okx",
                rate=0.00005,
                rate_8h=0.0004,
                interval_hours=8,
                predicted_rate=0.00006,
            ),
        ]
        n = writer.append_funding_rates(records)
        assert n == 2

        partition = tmp_path / FUNDING_RATES_DIRNAME / "dt=2026-05-08"
        assert partition.is_dir()
        files = list(partition.glob("*.parquet"))
        assert len(files) == 1
        # Schema is enforced on write.
        assert pq.read_schema(files[0]).equals(FUNDING_RATES_PYARROW_SCHEMA, check_metadata=False)

    def test_prices_round_trip(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_prices(
            [
                PriceRecord(timestamp=_TS, symbol="BTCUSDT", exchange="binance", price=70000.0),
                PriceRecord(timestamp=_TS, symbol="ETHUSDT", exchange="okx", price=3500.0),
            ]
        )
        files = list((tmp_path / PRICES_HOURLY_DIRNAME).rglob("*.parquet"))
        assert len(files) == 1
        assert pq.read_schema(files[0]).equals(PRICES_HOURLY_PYARROW_SCHEMA, check_metadata=False)

    def test_liquidity_round_trip(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_liquidity(
            [
                LiquidityRecord(
                    timestamp=_TS,
                    symbol="BTCUSDT",
                    exchange="binance",
                    oi_usd=1_000_000.0,
                    bid_ask_pct=0.01,
                    depth_usd=50_000.0,
                    best_bid=69_999.5,
                    best_ask=70_000.5,
                ),
                # Aster-style record without BBO (writer should null these)
                LiquidityRecord(
                    timestamp=_TS,
                    symbol="ALTUSDT",
                    exchange="aster",
                    oi_usd=100_000.0,
                    bid_ask_pct=0.05,
                    depth_usd=5_000.0,
                ),
            ]
        )
        files = list((tmp_path / LIQUIDITY_DIRNAME).rglob("*.parquet"))
        assert len(files) == 1
        assert pq.read_schema(files[0]).equals(LIQUIDITY_PYARROW_SCHEMA, check_metadata=False)

    def test_midnight_rollover_splits_partitions(self, tmp_path: Path) -> None:
        """A batch spanning two UTC dates ends up in two partitions."""
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        late = datetime(2026, 5, 8, 23, 59, 0, tzinfo=UTC)
        early = datetime(2026, 5, 9, 0, 1, 0, tzinfo=UTC)
        n = writer.append_prices(
            [
                PriceRecord(timestamp=late, symbol="BTCUSDT", exchange="binance", price=70000.0),
                PriceRecord(timestamp=early, symbol="BTCUSDT", exchange="binance", price=70010.0),
            ]
        )
        assert n == 2
        partitions = sorted((tmp_path / PRICES_HOURLY_DIRNAME).glob("dt=*"))
        assert [p.name for p in partitions] == ["dt=2026-05-08", "dt=2026-05-09"]

    def test_stats_counts_rows_and_bytes(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_funding_rates(
            [
                FundingRateRecord(
                    timestamp=_TS,
                    symbol=f"S{i}USDT",
                    exchange="binance",
                    rate=0.0,
                    rate_8h=0.0,
                    interval_hours=8,
                )
                for i in range(5)
            ]
        )
        stats = writer.stats()
        assert stats["funding_rates"]["records"] == 5
        assert stats["funding_rates"]["size_mb"] > 0
        assert stats["prices"]["records"] == 0
        assert stats["liquidity"]["records"] == 0


# Reader-side: reads what the writer wrote


class TestParquetRateRepository:
    def test_get_series_round_trip(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        ts = _TS
        writer.append_funding_rates(
            [
                FundingRateRecord(
                    timestamp=ts - timedelta(hours=h),
                    symbol="BTCUSDT",
                    exchange="binance",
                    rate=0.0001,
                    rate_8h=0.0008,
                    interval_hours=8,
                )
                for h in range(5)
            ]
        )

        repo = ParquetRateRepository(
            funding_path=str(tmp_path / FUNDING_RATES_DIRNAME),
            interval_provider=_StubIntervalProvider(),  # type: ignore[arg-type]
        )
        series = asyncio.run(
            repo.get_series(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("binance"),
                until=ts,
                lookback_days=1,
            )
        )
        assert len(series.samples) == 5
        # Each sample's hourly rate should match what the CSV repo would have
        # produced - for binance rate_8h/8 path triggers when ratio>1.5.
        for sample in series.samples:
            assert sample.rate.hourly == pytest.approx(Decimal("0.0001"), rel=Decimal("0.001"))

    def test_list_symbols_for_exchange(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_funding_rates(
            [
                FundingRateRecord(
                    timestamp=_TS,
                    symbol=sym,
                    exchange="binance",
                    rate=0.0,
                    rate_8h=0.0,
                    interval_hours=8,
                )
                for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
            ]
        )
        repo = ParquetRateRepository(
            funding_path=str(tmp_path / FUNDING_RATES_DIRNAME),
            interval_provider=_StubIntervalProvider(),  # type: ignore[arg-type]
        )
        symbols = asyncio.run(repo.list_symbols_for_exchange(Exchange("binance")))
        assert {s.value for s in symbols} == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}

    def test_incremental_picks_up_new_fragment(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_funding_rates(
            [
                FundingRateRecord(
                    timestamp=_TS - timedelta(hours=1),
                    symbol="BTCUSDT",
                    exchange="binance",
                    rate=0.0,
                    rate_8h=0.0,
                    interval_hours=8,
                )
            ]
        )

        repo = ParquetRateRepository(
            funding_path=str(tmp_path / FUNDING_RATES_DIRNAME),
            interval_provider=_StubIntervalProvider(),  # type: ignore[arg-type]
        )
        series = asyncio.run(
            repo.get_series(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("binance"),
                until=_TS,
                lookback_days=1,
            )
        )
        assert len(series.samples) == 1

        # Daemon writes a second fragment in the same partition.
        writer.append_funding_rates(
            [
                FundingRateRecord(
                    timestamp=_TS,
                    symbol="BTCUSDT",
                    exchange="binance",
                    rate=0.0,
                    rate_8h=0.0,
                    interval_hours=8,
                )
            ]
        )
        # Production has a 60s TTL on disk rescan to keep get_series cheap on
        # the scan-tick hot path (~1000 calls per tick); the operator /reload
        # hook is the documented way to force a refresh inside that window,
        # which is exactly what we exercise here.
        repo.reload()
        series = asyncio.run(
            repo.get_series(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("binance"),
                until=_TS,
                lookback_days=1,
            )
        )
        assert len(series.samples) == 2


class TestParquetBasisRangeReader:
    def test_basis_range_round_trip(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        # Mock a 24h window: long (binance) and short (aster) prices.
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        records: list[PriceRecord] = []
        for h in range(4):
            ts = now - timedelta(hours=h)
            records.append(PriceRecord(timestamp=ts, symbol="BTCUSDT", exchange="binance", price=70_000.0 + h * 100))
            records.append(PriceRecord(timestamp=ts, symbol="BTCUSDT", exchange="aster", price=70_000.0))
        writer.append_prices(records)

        reader = ParquetBasisRangeReader(prices_path=str(tmp_path / PRICES_HOURLY_DIRNAME))
        rng = reader.basis_range_24h_pct(
            symbol=Symbol("BTCUSDT"),
            long_exchange=Exchange("binance"),
            short_exchange=Exchange("aster"),
        )
        assert rng is not None
        # Three samples deviate; the spread should be observable.
        assert rng > Decimal("0.3")


class TestParquetVolatilityChecker:
    def test_low_vol_passes(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        # 20 prices forming a flat-ish series - vol near zero.
        writer.append_prices(
            [
                PriceRecord(
                    timestamp=now - timedelta(hours=h),
                    symbol="STABLE",
                    exchange="binance",
                    price=100.0 + (0.01 if h % 2 == 0 else 0.0),
                )
                for h in range(20)
            ]
        )
        checker = ParquetVolatilityChecker(
            prices_path=str(tmp_path / PRICES_HOURLY_DIRNAME),
            thresholds=VolatilityThresholds(max_annualized_vol=5.0, window_hours=168),
            blocking=True,
        )
        assert asyncio.run(checker.check(symbol=Symbol("STABLE"))) is True

    def test_no_data_passes(self, tmp_path: Path) -> None:
        # Empty dataset - checker should pass-through.
        checker = ParquetVolatilityChecker(
            prices_path=str(tmp_path / PRICES_HOURLY_DIRNAME),
            thresholds=VolatilityThresholds(),
            blocking=True,
        )
        assert asyncio.run(checker.check(symbol=Symbol("UNKNOWN"))) is True


class TestParquetLiquidityChecker:
    def test_score_with_recent_snapshot(self, tmp_path: Path) -> None:
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        now = datetime.now(UTC)
        writer.append_liquidity(
            [
                LiquidityRecord(
                    timestamp=now,
                    symbol="BTCUSDT",
                    exchange="binance",
                    oi_usd=100_000_000.0,
                    bid_ask_pct=0.01,
                    depth_usd=10_000.0,
                ),
                LiquidityRecord(
                    timestamp=now,
                    symbol="BTCUSDT",
                    exchange="aster",
                    oi_usd=10_000_000.0,
                    bid_ask_pct=0.05,
                    depth_usd=5_000.0,
                ),
            ]
        )
        checker = ParquetLiquidityChecker(
            liquidity_path=str(tmp_path / LIQUIDITY_DIRNAME),
            thresholds=LiquidityThresholds(min_oi_multiple=10, min_depth_ratio=2),
            blocking=True,
        )
        score = asyncio.run(
            checker.score(
                symbol=Symbol("BTCUSDT"),
                pair=ExchangePair(
                    long_exchange=Exchange("aster"),
                    short_exchange=Exchange("binance"),
                    dex_side=ExchangeKind.DEX,
                ),
                notional_usd=Decimal("600"),
            )
        )
        # Both snapshots clear thresholds -> Ratio.one()
        assert score.fraction == Decimal("1")
