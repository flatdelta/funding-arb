from __future__ import annotations

import asyncio
import bisect
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast, overload

import numpy as np
import polars as pl
from structlog import get_logger

from bot.application.ports.funding_interval_provider import FundingIntervalProvider
from bot.domain.errors import InvalidFundingIntervalError
from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.profiles import try_profile_for
from shared.market_data_schema import FUNDING_RATES_PYARROW_SCHEMA, all_partition_files, scan_dataset


logger = get_logger()


_FALLBACK_INTERVAL_HOURS: int = 8

# Pairs already warned about an unsupported interval - see _safe_funding_rate.
_WARNED_UNSUPPORTED_INTERVAL: set[tuple[str, str]] = set()

# Minimum interval between disk rescans.
_REFRESH_TTL_SECONDS: int = 60


def _cex_exchange_names() -> list[str]:
    """Names of CEX venues from the profile registry."""
    from bot.infrastructure.exchanges.profiles import all_profiles

    return [name for name, p in all_profiles().items() if p.category == "cex"]


_PRESCAN_RECENCY_DAYS = 14


def _prescan_1h_from_frame(df: pl.DataFrame) -> set[tuple[str, str]]:
    """Snapshot of (symbol, exchange) pairs on CEX venues whose CURRENT cadence is 1h: majority of rows
    in the trailing 14 days say interval 1.
    """
    if df.is_empty():  # pragma: no cover - first-load fast path; covered indirectly via initial-load test
        return set()
    cex = df.filter(pl.col("exchange").is_in(_cex_exchange_names()))
    if cex.is_empty():  # pragma: no cover - no CEX rows in dataset
        return set()
    cutoff = cast("datetime", cex.get_column("timestamp").max()) - timedelta(days=_PRESCAN_RECENCY_DAYS)
    recent = cex.filter(pl.col("timestamp") >= cutoff)
    if recent.is_empty():  # pragma: no cover - defensive; cutoff derives from max so never empty
        recent = cex
    grp = recent.group_by(["symbol", "exchange"]).agg((pl.col("interval_hours") == 1.0).mean().alias("frac_1h"))
    return {(row["symbol"], row["exchange"]) for row in grp.filter(pl.col("frac_1h") > 0.5).iter_rows(named=True)}


def _safe_funding_rate(
    *,
    hourly: Decimal,
    iv: int,
    symbol: Symbol,
    exchange: Exchange,
) -> FundingRate:
    """Build a FundingRate from a normalised hourly rate + per-row interval."""
    candidate = iv if iv > 0 else _FALLBACK_INTERVAL_HOURS
    try:
        period_rate = hourly * Decimal(candidate)
        return FundingRate(period_rate, candidate)
    except InvalidFundingIntervalError:  # pragma: no cover - DAMUSDT-class unsupported-interval guard
        key = (str(symbol), exchange.name)
        if key not in _WARNED_UNSUPPORTED_INTERVAL:
            _WARNED_UNSUPPORTED_INTERVAL.add(key)
            logger.warning(
                "parquet_rate_repo_unsupported_interval",
                symbol=str(symbol),
                exchange=exchange.name,
                interval_hours=iv,
                fallback=_FALLBACK_INTERVAL_HOURS,
            )
        fallback_period_rate = hourly * Decimal(_FALLBACK_INTERVAL_HOURS)
        return FundingRate(fallback_period_rate, _FALLBACK_INTERVAL_HOURS)


class _LazySamples(Sequence):
    """Sequence facade over parallel slices that builds RateSample on access."""

    __slots__ = ("_exchange", "_hourly", "_iv", "_symbol", "_ts")

    def __init__(
        self,
        *,
        ts: list[datetime],
        hourly: list[Decimal],
        iv: list[int],
        symbol: Symbol,
        exchange: Exchange,
    ) -> None:
        self._ts = ts
        self._hourly = hourly
        self._iv = iv
        self._symbol = symbol
        self._exchange = exchange

    def __len__(self) -> int:
        return len(self._ts)

    def _build(self, i: int) -> RateSample:
        return RateSample(
            timestamp=self._ts[i],
            rate=_safe_funding_rate(
                hourly=self._hourly[i],
                iv=self._iv[i],
                symbol=self._symbol,
                exchange=self._exchange,
            ),
        )

    @overload
    def __getitem__(self, index: int) -> RateSample: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[RateSample, ...]: ...

    def __getitem__(self, index: int | slice) -> RateSample | tuple[RateSample, ...]:
        if isinstance(index, slice):
            return tuple(self._build(i) for i in range(*index.indices(len(self._ts))))
        return self._build(index)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, tuple | list | _LazySamples):
            return len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))
        return NotImplemented

    def __hash__(self) -> int:  # pragma: no cover - RateSeries is rarely hashed
        return hash(tuple(self))


class _CachedSeries:
    """Pre-sorted parallel arrays for one (sym, exch)."""

    __slots__ = ("hourly", "hourly_f64", "iv", "ts", "ts_ns")

    def __init__(self) -> None:
        self.ts: list[datetime] = []
        self.hourly: list[Decimal] = []
        self.iv: list[int] = []
        # Stage B numpy parallel arrays for vectorized compute. Built lazily in
        # `freeze_numpy_views` after sort to avoid per-append numpy churn.
        self.ts_ns: np.ndarray | None = None
        self.hourly_f64: np.ndarray | None = None

    def append(self, ts: datetime, hourly: Decimal, iv: int) -> None:
        self.ts.append(ts)
        self.hourly.append(hourly)
        self.iv.append(iv)
        # Invalidate numpy views; rebuilt by freeze_numpy_views before next read.
        self.ts_ns = None
        self.hourly_f64 = None

    def sort_by_timestamp(self) -> None:
        """Sort all three lists in lock-step. Called once after first-load absorb; incremental absorbs
        append in order (parquet fragment files sort by write time so timestamps are monotonic
        across them).
        """
        if len(self.ts) <= 1:
            return
        order = sorted(range(len(self.ts)), key=self.ts.__getitem__)
        self.ts = [self.ts[i] for i in order]
        self.hourly = [self.hourly[i] for i in order]
        self.iv = [self.iv[i] for i in order]

    def freeze_numpy_views(self) -> None:
        """(Re)build the int64-ns / float64 parallel arrays used by the vectorized compute path. Cheap
        relative to FundingRate construction but still O(n), so call once per absorb cycle, not per
        get_series.
        """
        if not self.ts:  # pragma: no cover - empty-cache guard
            self.ts_ns = np.empty(0, dtype=np.int64)
            self.hourly_f64 = np.empty(0, dtype=np.float64)
            return
        self.ts_ns = np.fromiter(
            (int(t.timestamp() * 1_000_000_000) for t in self.ts),
            dtype=np.int64,
            count=len(self.ts),
        )
        self.hourly_f64 = np.fromiter(
            (float(r) for r in self.hourly),
            dtype=np.float64,
            count=len(self.hourly),
        )


class ParquetRateRepository:
    """Implements RateRepository over the partitioned funding_rates dataset."""

    def __init__(
        self,
        *,
        funding_path: str | Path,
        interval_provider: FundingIntervalProvider,
        retention_days: int | None = None,
        window: tuple[datetime, datetime] | None = None,
    ) -> None:
        self._root = Path(funding_path)
        self._interval_provider = interval_provider
        # An ABSOLUTE partition window, for readers that replay a fixed
        # historical span rather than trailing the present.
        self._window = window
        # Only load partitions newer than this many days (None = whole
        # dataset).
        self._retention_days = retention_days

        self._cache: dict[tuple[Symbol, Exchange], _CachedSeries] | None = None
        self._seen_files: set[Path] = set()
        self._known_1h: set[tuple[str, str]] = set()
        # Monotonic-clock timestamp of last successful disk rescan. Compared
        # against _REFRESH_TTL_SECONDS to short-circuit the rglob hot-path.
        self._last_refresh_at: datetime | None = None
        # In-flight warm incremental refresh; also the strong ref that keeps
        # the task alive (the loop holds tasks weakly).
        self._refresh_task: asyncio.Task[None] | None = None

        self._lock = asyncio.Lock()

    # RateRepository Protocol

    async def get_series(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        until: datetime,
        lookback_days: int,
    ) -> RateSeries:
        async with self._lock:
            await self._ensure_fresh()
            cached = self._cache.get((symbol, exchange)) if self._cache else None

        if cached is None or not cached.ts:
            return RateSeries.empty(symbol=symbol, exchange=exchange)

        cutoff = until - timedelta(days=lookback_days)
        # bisect_left/right give the in-window slice indices in O(log n). The
        # cache is sorted ascending by timestamp; both lo/hi land at the
        # interval [cutoff, until] inclusive (bisect_right on the upper bound).
        lo = bisect.bisect_left(cached.ts, cutoff)
        hi = bisect.bisect_right(cached.ts, until)
        if lo >= hi:  # pragma: no cover - empty-window guard
            return RateSeries.empty(symbol=symbol, exchange=exchange)

        # RateSample (and the FundingRate VO inside it) is materialised LAZILY,
        # per element, on access - see _LazySamples. The eager tuple this
        # replaced was sized for ~170 entries per 7-day window (hourly backfill
        # data); the daemon now samples every 5-15 min, so a window holds
        # thousands of rows, and phase 1 slices ~8k series per scan.
        ts_slice_list = cached.ts[lo:hi]
        hourly_slice_list = cached.hourly[lo:hi]
        iv_slice_list = cached.iv[lo:hi]
        samples_slice = _LazySamples(
            ts=ts_slice_list,
            hourly=hourly_slice_list,
            iv=iv_slice_list,
            symbol=symbol,
            exchange=exchange,
        )
        timestamps_slice = tuple(ts_slice_list)
        hourly_slice = tuple(hourly_slice_list)
        # Numpy slices are views - zero-copy. Stage B fast path in compute()
        # consumes these; absent slices force the Decimal/Python fallback.
        ts_ns_slice = cached.ts_ns[lo:hi] if cached.ts_ns is not None else None
        hourly_f64_slice = cached.hourly_f64[lo:hi] if cached.hourly_f64 is not None else None
        # _from_sorted_unchecked skips the O(n) verification + parallel-array
        # rebuild that RateSeries.__post_init__ runs by default - we just
        # sliced from already-sorted, already-parallel cache lists.
        return RateSeries._from_sorted_unchecked(
            symbol=symbol,
            exchange=exchange,
            # Runtime duck-typing: _LazySamples implements the full Sequence
            # protocol consumers use (len/index/slice/iterate/eq).
            samples=cast("tuple[RateSample, ...]", samples_slice),
            timestamps=timestamps_slice,
            hourly_rates=hourly_slice,
            ts_ns=ts_ns_slice,
            hourly_f64=hourly_f64_slice,
        )

    async def list_symbols_for_exchange(self, exchange: Exchange) -> list[Symbol]:
        async with self._lock:
            await self._ensure_fresh()
            if self._cache is None:  # pragma: no cover - empty-cache fallback (no fragments)
                return []
            return list({s for (s, e) in self._cache if e == exchange})

    async def list_exchanges_for_symbol(self, symbol: Symbol) -> list[Exchange]:
        async with self._lock:
            await self._ensure_fresh()
            if self._cache is None:  # pragma: no cover - empty-cache fallback (no fragments)
                return []
            return list({e for (s, e) in self._cache if s == symbol})

    # Raw access for spread cache

    def get_raw_with_intervals(  # pragma: no cover - spread-cache helper covered via simulator
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        until: datetime,
        lookback_days: int,
    ) -> list[tuple[datetime, Decimal, int]]:
        """Return raw (timestamp, hourly_rate, interval_hours) for spread cache."""
        # Sync path: only the cold load runs here.
        if self._cache is None:
            self._refresh()
        cached = self._cache.get((symbol, exchange)) if self._cache else None
        if cached is None:
            return []
        cutoff = until - timedelta(days=lookback_days)
        lo = bisect.bisect_left(cached.ts, cutoff)
        hi = bisect.bisect_right(cached.ts, until)
        return list(
            zip(
                cached.ts[lo:hi],
                cached.hourly[lo:hi],
                cached.iv[lo:hi],
                strict=True,
            )
        )

    # Reload API

    def reload(self) -> None:  # pragma: no cover - operator hook (telegram /reload)
        """Force full reload on next query."""
        # Cancel an in-flight incremental refresh: its rows are re-read by the
        # coming cold load, and letting it apply on top would duplicate
        # samples.
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        self._cache = None
        self._seen_files = set()
        self._last_refresh_at = None

    # Internal - refresh

    async def _ensure_fresh(self) -> None:
        """Refresh driver for the async read paths (call under ``self._lock``)."""
        if self._cache is None:
            self._refresh()
            return
        if self._last_refresh_at is not None:
            age = (datetime.now(UTC) - self._last_refresh_at).total_seconds()
            if age < _REFRESH_TTL_SECONDS:
                return
        if self._refresh_task is not None and not self._refresh_task.done():
            return  # single-flight: one incremental refresh at a time
        if not self._root.exists():  # pragma: no cover - dataset-missing guard
            return
        all_files = self._retained_partition_files()
        # Record the rescan time even when no new files appeared, so we don't
        # re-rglob on every subsequent call within the TTL window.
        self._last_refresh_at = datetime.now(UTC)
        new_files = tuple(p for p in all_files if p not in self._seen_files)
        if not new_files:
            return
        self._refresh_task = asyncio.create_task(
            self._refresh_incremental(new_files),
            name="funding_rate_repo_refresh",
        )
        self._refresh_task.add_done_callback(self._on_refresh_done)

    async def _refresh_incremental(self, new_files: tuple[Path, ...]) -> None:
        updates = await asyncio.to_thread(self._parse_fragments, new_files)
        async with self._lock:
            if self._cache is None:  # pragma: no cover - reload() raced us; cold load re-reads
                return
            self._apply_updates(updates)
            # Only after a successful apply - a failed refresh leaves the files
            # unseen so the next TTL expiry retries them.
            self._seen_files.update(new_files)

    def _on_refresh_done(self, task: asyncio.Task[None]) -> None:
        # Consume the outcome so a failed refresh never becomes an "exception
        # was never retrieved" warning.
        if task.cancelled():  # pragma: no cover - reload()/shutdown path
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("parquet_rate_repo_refresh_failed", error=repr(exc)[:200])

    async def wait_for_refresh(self) -> None:
        """Await the in-flight incremental refresh, if any (test hook)."""
        if self._refresh_task is not None:
            await self._refresh_task

    def _parse_fragments(
        self, files: tuple[Path, ...]
    ) -> list[tuple[tuple[Symbol, Exchange], list[tuple[datetime, Decimal, int]], np.ndarray, np.ndarray]]:
        """Read + normalise new fragments into per-series row batches (thread)."""
        df = scan_dataset(list(files), FUNDING_RATES_PYARROW_SCHEMA).collect()
        grouped: dict[tuple[Symbol, Exchange], list[tuple[datetime, Decimal, int]]] = {}
        for row in df.iter_rows(named=True):
            parsed = self._normalize_row(row)
            if parsed is None:  # pragma: no cover - malformed-row guard
                continue
            key, ts, hourly, iv_int = parsed
            grouped.setdefault(key, []).append((ts, hourly, iv_int))

        updates = []
        for key, rows in grouped.items():
            ts_ns_tail = np.fromiter(
                (int(t.timestamp() * 1_000_000_000) for t, _h, _iv in rows),
                dtype=np.int64,
                count=len(rows),
            )
            hourly_tail = np.fromiter(
                (float(h) for _t, h, _iv in rows),
                dtype=np.float64,
                count=len(rows),
            )
            updates.append((key, rows, ts_ns_tail, hourly_tail))
        return updates

    def _apply_updates(
        self,
        updates: list[tuple[tuple[Symbol, Exchange], list[tuple[datetime, Decimal, int]], np.ndarray, np.ndarray]],
    ) -> None:
        """Append parsed rows into the live cache (event loop, no awaits)."""
        assert self._cache is not None
        rows_total = 0
        for key, rows, ts_ns_tail, hourly_tail in updates:
            bucket = self._cache.get(key)
            if bucket is None:
                bucket = _CachedSeries()
                self._cache[key] = bucket
            prior_len = len(bucket.ts)
            # Deliberately not bucket.append(): that nulls the frozen views;
            # here they are replaced in the same loop slice.
            for ts, hourly, iv_int in rows:
                bucket.ts.append(ts)
                bucket.hourly.append(hourly)
                bucket.iv.append(iv_int)
            rows_total += len(rows)
            if bucket.ts_ns is not None and bucket.hourly_f64 is not None and len(bucket.ts_ns) == prior_len:
                bucket.ts_ns = np.concatenate((bucket.ts_ns, ts_ns_tail))
                bucket.hourly_f64 = np.concatenate((bucket.hourly_f64, hourly_tail))
            else:
                # New bucket, or views out of sync (shouldn't happen) - full
                # rebuild for this series only.
                bucket.freeze_numpy_views()
        logger.debug(
            "parquet_rate_repo_incremental_applied",
            series=len(updates),
            rows=rows_total,
        )

    def _refresh(self) -> None:
        # Cold-load path: every caller gates on `self._cache is None`
        # (_ensure_fresh, get_raw_with_intervals), so no TTL fast-path is
        # needed here - warm refreshes ride _ensure_fresh's background task.
        first_load = self._cache is None
        if first_load:
            self._cache = {}
            self._seen_files = set()

        if not self._root.exists():  # pragma: no cover - dataset-missing diagnostic; covered by 503 path
            if first_load:
                logger.warning("parquet_dataset_missing", path=str(self._root))
            return

        all_files = self._retained_partition_files()
        # Record the rescan time even when no new files appeared, so we don't
        # re-rglob on every subsequent call within the TTL window.
        self._last_refresh_at = datetime.now(UTC)
        new_files = [p for p in all_files if p not in self._seen_files]
        if not new_files:  # pragma: no cover - no-new-files fast-path
            return

        df = scan_dataset(new_files, FUNDING_RATES_PYARROW_SCHEMA).collect()

        if first_load:  # pragma: no branch - first_load is True path; False covered by separate test
            # Pre-scan the freshly-read frame to learn which (symbol, exchange)
            # CEX pairs ever appear with interval_hours == 1 - needed by the
            # cold-cache fallback inside `_normalize_cex` before we start
            # normalising rows. Mirrors CsvRateRepository._prescan_1h_tokens
            # but runs over the in-memory dataframe (no second IO pass).
            self._known_1h = _prescan_1h_from_frame(df)

        self._absorb_dataframe(df)
        self._seen_files.update(new_files)

        assert self._cache is not None  # set above when first_load, else preexisting

        if first_load:
            # Sort each series by timestamp; subsequent incremental loads
            # append to already-sorted lists in roughly chronological order
            # (fragment filenames sort by write time).
            for cached in self._cache.values():
                cached.sort_by_timestamp()
            logger.info(
                "parquet_rate_repo_initial_load",
                files=len(new_files),
                series=len(self._cache),
            )
        else:  # pragma: no cover - incremental log branch
            logger.debug(
                "parquet_rate_repo_incremental",
                new_files=len(new_files),
            )

        # Stage B: rebuild numpy views for every series touched in this absorb
        # cycle. The `append` calls in _absorb_dataframe invalidated `ts_ns` /
        # `hourly_f64` on the bucket; freezing once now keeps the hot get_series
        # path zero-cost (slice-only).
        for cached in self._cache.values():  # pragma: no branch - freeze-views loop
            if cached.ts_ns is None:  # pragma: no branch - paired refresh-cycle invariant
                cached.freeze_numpy_views()

    def _retained_partition_files(self) -> list[Path]:
        """Partition fragments the caller could possibly need."""
        files = all_partition_files(self._root)
        lo, hi = self._partition_bounds()
        if lo is None and hi is None:
            return files
        kept: list[Path] = []
        for path in files:
            name = path.parent.name
            if not name.startswith("dt="):
                kept.append(path)
                continue
            day = name[3:]
            if (lo is None or day >= lo) and (hi is None or day <= hi):
                kept.append(path)
        return kept

    def _partition_bounds(self) -> tuple[str | None, str | None]:
        """``(first, last)`` partition dates to keep, as ISO strings."""
        if self._window is not None:
            start, end = self._window
            return start.date().isoformat(), end.date().isoformat()
        if self._retention_days is not None:
            return (datetime.now(UTC) - timedelta(days=self._retention_days)).date().isoformat(), None
        return None, None

    def _absorb_dataframe(self, df: pl.DataFrame) -> None:
        """Append rows from `df` into the per-series cache."""
        assert self._cache is not None
        if df.is_empty():  # pragma: no cover - empty-dataframe absorb early-out
            return
        for row in df.iter_rows(named=True):
            parsed = self._normalize_row(row)
            if parsed is None:  # pragma: no cover - malformed-row guard
                continue
            key, ts, hourly, iv_int = parsed
            bucket = self._cache.get(key)
            if bucket is None:
                bucket = _CachedSeries()
                self._cache[key] = bucket
            bucket.append(ts, hourly, iv_int)

    def _normalize_row(self, row: dict[str, Any]) -> tuple[tuple[Symbol, Exchange], datetime, Decimal, int] | None:
        """Parse + normalise one dataframe row; None drops a malformed row."""
        try:
            ts: datetime = row["timestamp"]
            symbol = row["symbol"]
            exchange = row["exchange"]
            rate = Decimal(str(row["rate"]))
            rate_8h = Decimal(str(row["rate_8h"]))
            csv_iv = Decimal(str(row["interval_hours"]))
        except KeyError, TypeError, ValueError:  # pragma: no cover - malformed-row guard
            return None

        try:
            hourly = self._normalize(
                exchange=exchange,
                rate=rate,
                rate_8h=rate_8h,
                csv_iv=csv_iv,
                symbol=symbol,
            )
        except ValueError, ArithmeticError:  # pragma: no cover - normalisation arithmetic guard
            return None

        return (Symbol(symbol), Exchange(exchange)), ts, hourly, int(csv_iv)

    # Normalisation

    def _normalize(
        self,
        *,
        exchange: str,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
        symbol: str,
    ) -> Decimal:
        # DEX venues: per-venue formula on the profile (Aster prefers rate_8h,
        # Lighter divides by 8, others use the default rate/csv_iv). CEX
        # venues: 4-path heuristic in _normalize_cex because it needs the
        # interval-provider cache and prescan set.
        profile = try_profile_for(Exchange(exchange))
        if profile is None or profile.is_dex:
            if profile is not None:
                return profile.normalize_funding_rate_to_hourly(
                    rate=rate,
                    rate_8h=rate_8h,
                    csv_iv=csv_iv,
                )
            iv = csv_iv if csv_iv > 0 else Decimal(8)
            return rate / iv
        return self._normalize_cex(
            rate=rate,
            rate_8h=rate_8h,
            csv_iv=csv_iv,
            symbol=symbol,
            exchange=exchange,
        )

    def _normalize_cex(
        self,
        *,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
        symbol: str,
        exchange: str,
    ) -> Decimal:
        # Path 1: rate_8h / rate ratio (handles cases where the daemon already
        # normalised rate_8h correctly).
        if rate_8h != 0 and abs(rate) > Decimal("0.00001"):
            ratio = abs(rate_8h / rate)
            if ratio > Decimal("1.5"):
                return rate_8h / Decimal(8)

        # Path 2: provider cache (warm after first tick).
        cached = self._interval_provider.get_cached_or_none(
            Symbol(symbol),
            Exchange(exchange),
        )
        if cached is not None:
            if cached == 1:
                return rate
            return rate / Decimal(cached)

        # Path 3: cold-cache fallback via prescan.
        key = (symbol, exchange)
        if key in self._known_1h:  # pragma: no cover - prescan-known-1h cold-cache fallback
            return rate
        if csv_iv > 1:  # pragma: no cover - cold-cache CEX fallback (path 3); covered by csv-era tests
            return rate / csv_iv
        return rate  # pragma: no cover - 1h-default fallback (path 3 final)
