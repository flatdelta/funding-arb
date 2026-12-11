"""Tests for ParquetRateRepository with FakeIntervalProvider."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


NOW = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _write_parquet(root: Path, rows: list[FundingRateRecord]) -> Path:
    """Write `rows` to a fresh parquet dataset at `root`."""
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_funding_rates(rows)
    return root / FUNDING_RATES_DIRNAME


def _record(
    *,
    hours_before: int,
    symbol: str,
    exchange: str,
    rate: str,
    rate_8h: str,
    interval: int,
    predicted: float | None = None,
) -> FundingRateRecord:
    return FundingRateRecord(
        timestamp=NOW - timedelta(hours=hours_before),
        symbol=symbol,
        exchange=exchange,
        rate=float(rate),
        rate_8h=float(rate_8h),
        interval_hours=interval,
        predicted_rate=predicted,
    )


class _FakeIntervalProvider:
    def __init__(self, overrides: dict[str, int] | None = None) -> None:
        self._overrides = overrides or {}

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        return self._overrides.get(f"{symbol}:{exchange}", 8)

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        key = f"{symbol}:{exchange}"
        if key in self._overrides:
            return self._overrides[key]
        return None


def _make_repo(funding_path: Path, overrides: dict[str, int] | None = None) -> ParquetRateRepository:
    return ParquetRateRepository(funding_path=funding_path, interval_provider=_FakeIntervalProvider(overrides))


class TestAsterNormalization:
    @pytest.mark.asyncio
    async def test_aster_uses_rate_8h(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [_record(hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1)],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0001")


class TestLighterNormalization:
    @pytest.mark.asyncio
    async def test_lighter_divides_by_8(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [_record(hours_before=1, symbol="ETHUSDT", exchange="lighter", rate="0.0008", rate_8h="0", interval=1)],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("ETHUSDT"), exchange=Exchange("lighter"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0001")


class TestBinanceNormalization:
    @pytest.mark.asyncio
    async def test_rate_8h_valid_when_ratio_high(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=1, symbol="BTCUSDT", exchange="binance", rate="0.0001", rate_8h="0.0008", interval=8
                )
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0001")

    @pytest.mark.asyncio
    async def test_known_1h_token_uses_rate_directly(self, tmp_path: Path) -> None:
        """ARIA-class: majority of recent rows say 1h -> a stray row carrying interval=8 still
        normalises as an hourly rate (no division).
        """
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=48,
                    symbol="ARIAUSDT",
                    exchange="binance",
                    rate="0.0005",
                    rate_8h="0.0005",
                    interval=1,
                ),
                _record(
                    hours_before=24,
                    symbol="ARIAUSDT",
                    exchange="binance",
                    rate="0.0004",
                    rate_8h="0.0004",
                    interval=1,
                ),
                _record(
                    hours_before=1, symbol="ARIAUSDT", exchange="binance", rate="0.0003", rate_8h="0.0003", interval=8
                ),
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("ARIAUSDT"), exchange=Exchange("binance"), until=NOW, lookback_days=7
        )
        assert series.samples[-1].rate.hourly == Decimal("0.0003")

    @pytest.mark.asyncio
    async def test_stale_1h_rows_do_not_poison_8h_token(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=72, symbol="IDUSDT", exchange="bybit", rate="0.0004", rate_8h="0.0004", interval=1
                ),
                _record(
                    hours_before=48, symbol="IDUSDT", exchange="bybit", rate="0.0004", rate_8h="0.0004", interval=8
                ),
                _record(
                    hours_before=24, symbol="IDUSDT", exchange="bybit", rate="0.0004", rate_8h="0.0004", interval=8
                ),
                _record(
                    hours_before=1, symbol="IDUSDT", exchange="bybit", rate="0.0004", rate_8h="0.0004", interval=8
                ),
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(symbol=Symbol("IDUSDT"), exchange=Exchange("bybit"), until=NOW, lookback_days=7)
        assert series.samples[-1].rate.hourly == Decimal("0.00005")  # 0.0004 / 8
        assert series.samples[-1].rate.interval_hours == 8

    @pytest.mark.asyncio
    async def test_csv_iv_used_when_not_1h_token(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=1, symbol="SOLUSDT", exchange="binance", rate="0.0004", rate_8h="0.0004", interval=4
                )
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("SOLUSDT"), exchange=Exchange("binance"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0001")

    @pytest.mark.asyncio
    async def test_provider_cached_interval_used(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [_record(hours_before=1, symbol="XUSDT", exchange="binance", rate="0.0004", rate_8h="0.0004", interval=1)],
        )
        repo = _make_repo(funding_path, overrides={"XUSDT:binance": 4})
        series = await repo.get_series(
            symbol=Symbol("XUSDT"), exchange=Exchange("binance"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0001")

    @pytest.mark.asyncio
    async def test_provider_says_1h_rate_not_divided(self, tmp_path: Path) -> None:
        """Provider=1h but csv_iv=4: provider wins, rate used as-is."""
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=1, symbol="SIGNUSDT", exchange="binance", rate="0.0006", rate_8h="0.0006", interval=4
                )
            ],
        )
        repo = _make_repo(funding_path, overrides={"SIGNUSDT:binance": 1})
        series = await repo.get_series(
            symbol=Symbol("SIGNUSDT"), exchange=Exchange("binance"), until=NOW, lookback_days=7
        )
        assert series.samples[0].rate.hourly == Decimal("0.0006")


class TestWindowing:
    @pytest.mark.asyncio
    async def test_lookback_filters_old_data(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=200, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1
                ),
                _record(
                    hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1
                ),
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert len(series) == 1


class TestListing:
    @pytest.mark.asyncio
    async def test_list_symbols_and_exchanges(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1
                ),
                _record(
                    hours_before=1, symbol="ETHUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1
                ),
                _record(
                    hours_before=1, symbol="BTCUSDT", exchange="binance", rate="0.0001", rate_8h="0.0008", interval=8
                ),
            ],
        )
        repo = _make_repo(funding_path)
        symbols = await repo.list_symbols_for_exchange(Exchange("aster"))
        assert {s.value for s in symbols} == {"BTCUSDT", "ETHUSDT"}
        exchanges = await repo.list_exchanges_for_symbol(Symbol("BTCUSDT"))
        assert {e.name for e in exchanges} == {"aster", "binance"}


class TestMissingDataset:
    @pytest.mark.asyncio
    async def test_returns_empty_series_when_dataset_missing(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "does_not_exist")
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert len(series) == 0


class TestIntervalPropagation:
    @pytest.mark.asyncio
    async def test_per_sample_interval_preserved(self, tmp_path: Path) -> None:
        """Interval per row must round-trip via the cache so the simulator sees the right cadence per
        sample (4h vs 8h matters for accrual).
        """
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(hours_before=8, symbol="X", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=4),
                _record(hours_before=1, symbol="X", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=8),
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(symbol=Symbol("X"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        intervals = [sample.rate.interval_hours for sample in series.samples]
        assert intervals == [4, 8]


class TestIncrementalBackgroundRefresh:
    """Warm refresh runs off-loop; readers serve the previous snapshot."""

    def _base_records(self) -> list[FundingRateRecord]:
        return [
            _record(hours_before=5, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1),
            _record(hours_before=4, symbol="BTCUSDT", exchange="aster", rate="0.0002", rate_8h="0.0016", interval=1),
        ]

    def _append(self, root: Path, rows: list[FundingRateRecord]) -> None:
        writer = ParquetMarketDataWriter(str(root))
        writer.initialize()
        writer.append_funding_rates(rows)

    @pytest.mark.asyncio
    async def test_new_fragment_applied_in_background(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(tmp_path, self._base_records())
        repo = _make_repo(funding_path)

        def _get():
            return repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)

        assert len(await _get()) == 2  # cold load (synchronous)
        await repo.wait_for_refresh()  # no task in flight - must be a no-op

        self._append(
            tmp_path,
            [_record(hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0003", rate_8h="0.0024", interval=1)],
        )
        # Age the TTL naturally (stale timestamp) rather than clearing it -
        # exercises the age>=TTL path the other tests skip via None.
        repo._last_refresh_at = datetime.now(UTC) - timedelta(seconds=2 * 60)

        # Stale-serve: this call spawns the background refresh and still
        # answers from the previous snapshot.
        assert len(await _get()) == 2
        await repo.wait_for_refresh()
        assert len(await _get()) == 3

    @pytest.mark.asyncio
    async def test_incremental_arrays_match_full_rebuild(self, tmp_path: Path) -> None:
        import numpy as np

        funding_path = _write_parquet(tmp_path, self._base_records())
        repo = _make_repo(funding_path)
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)

        self._append(
            tmp_path,
            [_record(hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0003", rate_8h="0.0024", interval=1)],
        )
        repo._last_refresh_at = None
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        await repo.wait_for_refresh()

        # Reference: a fresh repo cold-loads the same dataset in one pass.
        ref = _make_repo(funding_path)
        await ref.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)

        key = (Symbol("BTCUSDT"), Exchange("aster"))
        inc_bucket = repo._cache[key]
        ref_bucket = ref._cache[key]
        assert inc_bucket.ts == ref_bucket.ts
        assert inc_bucket.hourly == ref_bucket.hourly
        assert inc_bucket.iv == ref_bucket.iv
        np.testing.assert_array_equal(inc_bucket.ts_ns, ref_bucket.ts_ns)
        np.testing.assert_array_equal(inc_bucket.hourly_f64, ref_bucket.hourly_f64)
        assert len(inc_bucket.ts_ns) == len(inc_bucket.ts)

    @pytest.mark.asyncio
    async def test_new_series_in_fragment_creates_bucket(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(tmp_path, self._base_records())
        repo = _make_repo(funding_path)
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)

        self._append(
            tmp_path,
            [_record(hours_before=1, symbol="ETHUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1)],
        )
        repo._last_refresh_at = None
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        await repo.wait_for_refresh()

        series = await repo.get_series(
            symbol=Symbol("ETHUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert len(series) == 1

    @pytest.mark.asyncio
    async def test_single_flight_no_stacked_refreshes(self, tmp_path: Path) -> None:
        import threading

        funding_path = _write_parquet(tmp_path, self._base_records())
        repo = _make_repo(funding_path)
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)

        self._append(
            tmp_path,
            [_record(hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0003", rate_8h="0.0024", interval=1)],
        )

        # Gate the thread-side parse so the first refresh is provably still in
        # flight when the second read arrives.
        release = threading.Event()
        orig_parse = repo._parse_fragments

        def gated_parse(files):
            release.wait(timeout=5)
            return orig_parse(files)

        repo._parse_fragments = gated_parse

        repo._last_refresh_at = None
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        first_task = repo._refresh_task
        assert first_task is not None and not first_task.done()

        repo._last_refresh_at = None  # force past TTL again
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        assert repo._refresh_task is first_task  # no second task spawned

        release.set()
        await repo.wait_for_refresh()
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert len(series) == 3

    @pytest.mark.asyncio
    async def test_failed_refresh_retries_on_next_expiry(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(tmp_path, self._base_records())
        repo = _make_repo(funding_path)
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        seen_before = set(repo._seen_files)

        self._append(
            tmp_path,
            [_record(hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0003", rate_8h="0.0024", interval=1)],
        )

        orig_parse = repo._parse_fragments

        def boom(files):
            raise RuntimeError("corrupt fragment")

        repo._parse_fragments = boom
        repo._last_refresh_at = None
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        with pytest.raises(RuntimeError):
            await repo.wait_for_refresh()

        # Failure must not mark the files seen - the next expiry retries them.
        assert set(repo._seen_files) == seen_before

        repo._parse_fragments = orig_parse
        repo._last_refresh_at = None
        await repo.get_series(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7)
        await repo.wait_for_refresh()
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        assert len(series) == 3


class TestLazySamplesEquality:
    @pytest.mark.asyncio
    async def test_equals_materialised_tuple_and_rejects_scalar(self, tmp_path: Path) -> None:
        funding_path = _write_parquet(
            tmp_path,
            [
                _record(
                    hours_before=2, symbol="BTCUSDT", exchange="aster", rate="0.0001", rate_8h="0.0008", interval=1
                ),
                _record(
                    hours_before=1, symbol="BTCUSDT", exchange="aster", rate="0.0002", rate_8h="0.0016", interval=1
                ),
            ],
        )
        repo = _make_repo(funding_path)
        series = await repo.get_series(
            symbol=Symbol("BTCUSDT"), exchange=Exchange("aster"), until=NOW, lookback_days=7
        )
        materialised = tuple(series.samples)
        # Lazy facade must compare equal to its eager materialisation (this is
        # what keeps RateSeries dataclass equality + test asserts working).
        assert series.samples == materialised
        # Non-sequence comparison falls back to NotImplemented -> False.
        assert (series.samples == 12345) is False


class TestRetentionWindow:
    def _repo(self, root, days):
        from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository

        return ParquetRateRepository(
            funding_path=root,
            interval_provider=_FakeIntervalProvider({}),
            retention_days=days,
        )

    def _seed(self, root: Path, *day_offsets: int) -> list[Path]:
        from datetime import UTC, datetime, timedelta

        made = []
        for off in day_offsets:
            day = (datetime.now(UTC) - timedelta(days=off)).date().isoformat()
            part = root / f"dt={day}"
            part.mkdir(parents=True, exist_ok=True)
            f = part / "cycle_1.parquet"
            f.write_bytes(b"")  # content irrelevant: only the path filter is under test
            made.append(f)
        return made

    def test_keeps_only_recent_partitions(self, tmp_path: Path) -> None:
        fresh, edge, stale = self._seed(tmp_path, 1, 20, 40)
        kept = self._repo(tmp_path, 21)._retained_partition_files()
        assert fresh in kept and edge in kept
        assert stale not in kept

    def test_none_keeps_everything(self, tmp_path: Path) -> None:
        files = self._seed(tmp_path, 1, 200)
        kept = self._repo(tmp_path, None)._retained_partition_files()
        assert set(kept) == set(files)

    def test_unparsable_layout_is_kept(self, tmp_path: Path) -> None:
        # Fail-open: a layout change must never silently starve the cache.
        odd = tmp_path / "legacy"
        odd.mkdir(parents=True)
        f = odd / "cycle_1.parquet"
        f.write_bytes(b"")
        assert f in self._repo(tmp_path, 21)._retained_partition_files()
