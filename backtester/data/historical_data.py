"""Historical data loading for backtests."""

from __future__ import annotations

import bisect
import csv
import warnings
from collections import defaultdict
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # polars stays a lazy import at runtime
    import polars as pl

from bot.domain.value_objects.money import Price
from bot.domain.value_objects.symbol import Exchange, Symbol
from shared.market_data_schema import (
    LIQUIDITY_PYARROW_SCHEMA,
    PRICES_HOURLY_COLUMNS,
    PRICES_HOURLY_PYARROW_SCHEMA,
    all_partition_files,
    scan_dataset,
    verify_headers,
)


def _partition_files_in_window(
    files: list[Path],
    window: tuple[datetime, datetime] | None,
    *,
    pad_before_days: int,
    pad_after_days: int = 1,
) -> list[Path]:
    """Keep only fragments whose ``dt=YYYY-MM-DD`` partition can serve `window`."""
    if window is None:
        return files
    lo = (window[0] - timedelta(days=pad_before_days)).date().isoformat()
    hi = (window[1] + timedelta(days=pad_after_days)).date().isoformat()
    kept = []
    for f in files:
        name = f.parent.name
        if not name.startswith("dt="):
            kept.append(f)
            continue
        if lo <= name[3:] <= hi:
            kept.append(f)
    return kept


def _scope(lf: pl.LazyFrame, symbols: Collection[str] | None, exchanges: Collection[str] | None) -> pl.LazyFrame:
    """Restrict a scanned dataset to the universe a run can actually trade."""
    import polars as pl  # local, like the rest of this module: import cost

    if symbols:
        lf = lf.filter(pl.col("symbol").is_in(list(symbols)))
    if exchanges:
        lf = lf.filter(pl.col("exchange").is_in(list(exchanges)))
    return lf


class HistoricalPrices:
    def __init__(self) -> None:
        self._data: dict[tuple[Symbol, Exchange], list[tuple[datetime, Decimal]]] = {}
        self._ts_index: dict[tuple[Symbol, Exchange], list[datetime]] = {}

    @classmethod
    def from_csv(cls, path: str | Path) -> HistoricalPrices:
        obj = cls()
        p = Path(path)
        if not p.exists():
            return obj
        raw: dict[tuple[Symbol, Exchange], list[tuple[datetime, Decimal]]] = defaultdict(list)
        with p.open() as f:
            reader = csv.DictReader(f)
            verify_headers(reader.fieldnames, PRICES_HOURLY_COLUMNS)
            for row in reader:
                try:
                    ts = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                    sym = Symbol(row["symbol"])
                    exch = Exchange(row["exchange"])
                    price = Decimal(row["price"])
                    if price > 0:
                        raw[(sym, exch)].append((ts, price))
                except ValueError, KeyError, InvalidOperation:
                    continue
        for key, series in raw.items():
            series.sort(key=lambda x: x[0])
            obj._data[key] = series
            obj._ts_index[key] = [t for t, _ in series]
        return obj

    @classmethod
    def from_parquet(
        cls,
        path: str | Path,
        *,
        window: tuple[datetime, datetime] | None = None,
        symbols: Collection[str] | None = None,
        exchanges: Collection[str] | None = None,
    ) -> HistoricalPrices:
        """Load from the Hive-partitioned `prices_hourly` parquet dataset."""
        obj = cls()
        root = Path(path)
        if not root.exists():
            return obj
        files = _partition_files_in_window(all_partition_files(root), window, pad_before_days=8)
        if not files:
            return obj

        lf = _scope(scan_dataset(files, PRICES_HOURLY_PYARROW_SCHEMA), symbols, exchanges)
        df = lf.collect().sort("timestamp")
        if df.is_empty():
            return obj

        raw: dict[tuple[Symbol, Exchange], list[tuple[datetime, Decimal]]] = defaultdict(list)
        for row in df.iter_rows(named=True):
            try:
                ts: datetime = row["timestamp"]
                sym = Symbol(row["symbol"])
                exch = Exchange(row["exchange"])
                price = Decimal(str(row["price"]))
                if price > 0:
                    raw[(sym, exch)].append((ts, price))
            except ValueError, ArithmeticError:
                continue
        for key, series in raw.items():
            # Already roughly sorted by timestamp (df.sort above), but be
            # defensive for fragments that interleave per-symbol writes.
            series.sort(key=lambda x: x[0])
            obj._data[key] = series
            obj._ts_index[key] = [t for t, _ in series]
        return obj

    def get_price(self, *, symbol: Symbol, exchange: Exchange, at: datetime, tolerance_hours: int = 2) -> Price | None:
        """Return the most recent price sample at or before `at`, within `tolerance_hours` of `at`.
        Critically: never returns a future sample.
        """
        key = (symbol, exchange)
        ts_list = self._ts_index.get(key)
        if not ts_list:
            return None
        # bisect_right - 1 = index of last sample with ts <= at
        idx = bisect.bisect_right(ts_list, at) - 1
        if idx < 0:
            return None
        sample_ts = ts_list[idx]
        if at - sample_ts > timedelta(hours=tolerance_hours):
            return None
        return Price(self._data[key][idx][1])

    def is_stale(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        at: datetime,
        min_freeze_hours: int = 3,
        lookback_hours: int = 24,
    ) -> bool:
        """True if the price tail at `at` has been frozen for at least ``min_freeze_hours`` (i.e. the
        most recent K samples within ``lookback_hours`` all share the same value, where K spans
        >=`min_freeze_hours` of wall-clock time).
        """
        key = (symbol, exchange)
        ts_list = self._ts_index.get(key)
        if not ts_list:
            return True
        cutoff = at - timedelta(hours=lookback_hours)
        lo = bisect.bisect_left(ts_list, cutoff)
        hi = bisect.bisect_right(ts_list, at)
        if hi - lo < 2:
            return True
        series = self._data[key]
        # Walk back from the latest sample to find when the current value first
        # appeared. The freeze tail is the duration of that consecutive run;
        # the transition sample itself does not count.
        latest_ts, latest_price = series[hi - 1]
        slack = timedelta(minutes=5)
        threshold = timedelta(hours=min_freeze_hours) - slack
        for i in range(hi - 2, lo - 1, -1):
            _ts, price = series[i]
            if price != latest_price:
                run_start_ts = series[i + 1][0]
                return (latest_ts - run_start_ts) >= threshold
        # All samples in window equal: tail spans at least window length.
        return (latest_ts - series[lo][0]) >= threshold

    def symbols(self) -> set[Symbol]:
        return {s for s, _ in self._data}

    def basis_range_24h_pct(
        self,
        *,
        symbol: Symbol,
        long_exchange: Exchange,
        short_exchange: Exchange,
        at: datetime,
        lookback_hours: int = 24,
    ) -> Decimal | None:
        """(max_basis - min_basis) over the last `lookback_hours`, in percent."""
        long_key = (symbol, long_exchange)
        short_key = (symbol, short_exchange)
        long_idx = self._ts_index.get(long_key)
        short_idx = self._ts_index.get(short_key)
        if not long_idx or not short_idx:
            return None

        long_series = self._data[long_key]
        short_series = self._data[short_key]
        cutoff = at - timedelta(hours=lookback_hours)

        # Bucket samples by hour (last sample per bucket wins)
        def by_hour(series: list[tuple[datetime, Decimal]]) -> dict[datetime, Decimal]:
            out: dict[datetime, Decimal] = {}
            for ts, px in series:
                if ts < cutoff or ts > at:
                    continue
                bucket = ts.replace(minute=0, second=0, microsecond=0)
                out[bucket] = px
            return out

        long_by_hr = by_hour(long_series)
        short_by_hr = by_hour(short_series)

        bases: list[Decimal] = []
        for hr, l_px in long_by_hr.items():
            s_px = short_by_hr.get(hr)
            if s_px is None or s_px <= 0:
                continue
            bases.append((l_px - s_px) / s_px * Decimal(100))

        if len(bases) < 2:
            return None
        return max(bases) - min(bases)


# ``depth_basis`` value for a row that makes no claim about how its depth was
# measured.
BASIS_UNKNOWN = "unknown"

# Every basis a caller may ask for.
DEPTH_BASES = frozenset({"book", "rest", BASIS_UNKNOWN})


class HistoricalLiquidity:
    """Point-in-time liquidity snapshots for the backtester's entry gate."""

    # tolerance for "is this snapshot too stale to trust" - matches the
    # production checker's _LOOKBACK_HOURS window.
    _STALE_TOLERANCE_HOURS = 48

    def __init__(self) -> None:
        # (symbol, exchange) -> sorted [(ts, oi_usd, depth_usd, bid_ask_pct, depth_basis)]
        self._data: dict[tuple[Symbol, Exchange], list[tuple[datetime, float, float, float, str]]] = {}
        self._ts_index: dict[tuple[Symbol, Exchange], list[datetime]] = {}

    def is_empty(self) -> bool:
        """True when no snapshot was loaded at all."""
        return not self._data

    @classmethod
    def from_parquet(
        cls,
        path: str | Path,
        *,
        depth_basis: Iterable[str] | None = None,
        window: tuple[datetime, datetime] | None = None,
        symbols: Collection[str] | None = None,
        exchanges: Collection[str] | None = None,
    ) -> HistoricalLiquidity:
        """Load from the Hive-partitioned ``liquidity`` parquet dataset."""
        obj = cls()
        root = Path(path)
        if not root.exists():
            return obj
        # The gate reads point-in-time snapshots at tick times, so a day of
        # padding suffices - no lookback feature reaches further.
        files = _partition_files_in_window(all_partition_files(root), window, pad_before_days=1)
        if not files:
            return obj

        lf = _scope(scan_dataset(files, LIQUIDITY_PYARROW_SCHEMA), symbols, exchanges)
        df = lf.collect().sort("timestamp")
        if df.is_empty():
            return obj

        import polars as pl

        accepted = cls._validated_policy(depth_basis)
        basis = (
            pl.when(pl.col("depth_basis").is_null() | (pl.col("depth_basis") == ""))
            .then(pl.lit(BASIS_UNKNOWN))
            .otherwise(pl.col("depth_basis"))
        )
        df = df.with_columns(basis.alias("_basis"))
        census = dict(
            df.filter(pl.col("depth_usd") > 0).group_by("_basis").len().iter_rows()  # (basis, count)
        )
        if accepted is None:
            cls._warn_on_mixed_bases(census)
        else:
            df = cls._apply_basis_policy(df, census, accepted)

        raw: dict[tuple[Symbol, Exchange], list[tuple[datetime, float, float, float, str]]] = defaultdict(list)
        for row in df.iter_rows(named=True):
            try:
                ts: datetime = row["timestamp"]
                key = (Symbol(row["symbol"]), Exchange(row["exchange"]))
            except ValueError:
                continue
            # Mirror ParquetLiquidityChecker: null/missing -> 0.0.
            raw[key].append(
                (
                    ts,
                    float(row["oi_usd"] or 0.0),
                    float(row["depth_usd"] or 0.0),
                    float(row["bid_ask_pct"] or 0.0),
                    "" if row["_basis"] == BASIS_UNKNOWN else str(row["_basis"]),
                )
            )
        for key, series in raw.items():
            series.sort(key=lambda x: x[0])
            obj._data[key] = series
            obj._ts_index[key] = [t for t, *_ in series]
        return obj

    # depth_basis policy

    @staticmethod
    def _validated_policy(depth_basis: Iterable[str] | None) -> frozenset[str] | None:
        """The requested bases, or None for "accept everything"."""
        if depth_basis is None:
            return None
        accepted = frozenset(depth_basis)
        if not accepted:
            raise ValueError(
                "depth_basis was given as an empty set, which accepts no measurement "
                f"at all. Pass None to accept every basis, or name some of {sorted(DEPTH_BASES)}."
            )
        unknown = accepted - DEPTH_BASES
        if unknown:
            raise ValueError(
                f"depth_basis names {sorted(unknown)}, which the liquidity dataset never "
                f"writes. Valid values are {sorted(DEPTH_BASES)}."
            )
        return accepted

    @staticmethod
    def _warn_on_mixed_bases(census: dict[str, int]) -> None:
        """No policy asked for: say what the window holds, if it holds a mix."""
        if len(census) < 2:
            return
        breakdown = ", ".join(f"{basis}={count}" for basis, count in sorted(census.items()))
        warnings.warn(
            f"liquidity dataset mixes depth bases ({breakdown}). A depth-gated backtest "
            f"over this window compares quantities measured different ways: '{BASIS_UNKNOWN}' "
            f"rows were measured over REST at the "
            f"enrichment reach, 'book' rows are read from a real order book. Pass "
            f"depth_basis={{'book'}} to gate only on what was measured that way, or restrict "
            f"the window.",
            stacklevel=3,
        )

    @staticmethod
    def _apply_basis_policy(df: pl.DataFrame, census: dict[str, int], accepted: frozenset[str]) -> pl.DataFrame:
        import polars as pl

        kept = sum(count for basis, count in census.items() if basis in accepted)
        dropped = sum(count for basis, count in census.items() if basis not in accepted)
        if dropped and not kept:
            breakdown = ", ".join(f"{basis}={count}" for basis, count in sorted(census.items()))
            raise ValueError(
                f"depth_basis={sorted(accepted)} matches no depth in this window "
                f"(present: {breakdown}). Every depth-bearing row would be zeroed, which "
                f"turns the depth gate off while the config says it is on. Widen the basis "
                f"policy or move the window."
            )
        if dropped:
            warnings.warn(
                f"depth_basis={sorted(accepted)}: kept depth on {kept} rows, zeroed it on "
                f"{dropped}. Zeroed rows keep their open interest and spread; their depth "
                f"now reads as unmeasured, which liquidity_refuse_unmeasured decides.",
                stacklevel=3,
            )
        # Blank the basis alongside the depth.
        keep = pl.col("_basis").is_in(list(accepted))
        return df.with_columns(
            pl.when(keep).then(pl.col("depth_usd")).otherwise(0.0).alias("depth_usd"),
            pl.when(keep).then(pl.col("_basis")).otherwise(pl.lit(BASIS_UNKNOWN)).alias("_basis"),
        )

    def snapshot_at(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        at: datetime,
    ) -> tuple[float, float, float, str] | None:
        """Most recent (oi_usd, depth_usd, bid_ask_pct, depth_basis) at-or-before ``at``."""
        key = (symbol, exchange)
        ts_list = self._ts_index.get(key)
        if not ts_list:
            return None
        idx = bisect.bisect_right(ts_list, at) - 1
        if idx < 0:
            return None
        sample_ts = ts_list[idx]
        if at - sample_ts > timedelta(hours=self._STALE_TOLERANCE_HOURS):
            return None
        _, oi, depth, spread, basis = self._data[key][idx]
        return (oi, depth, spread, basis)


# `load_backtest_data` lives in `backtester.di` (composition root).
