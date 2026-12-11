"""PrecomputedSpreads - built-once, queried-many spread cache for the backtester."""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import structlog

from bot.application.ports.rate_repository import RateRepository
from bot.domain.value_objects.percentages import AnnualRate, Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol


logger = structlog.get_logger("backtester.spread_cache")


# Alignment tolerance: when pairing a short-side sample to the nearest
# long-side sample, drop the alignment if no long sample exists within this
# many seconds.
_TOLERANCE_SECONDS = 2 * 3600

# Hours in a year (365 * 24). Used for APR conversion from hourly rates.
_HOURS_PER_YEAR = Decimal(24 * 365)


@dataclass(frozen=True, slots=True)
class FastRateStats:
    """Subset of PairStats fields derivable from rates alone (no prices)."""

    avg_spread_apr_3d: AnnualRate
    avg_spread_apr_7d: AnnualRate
    stability_3d: Ratio
    stability_7d: Ratio
    streak_hours: Decimal
    max_negative_streak_h: Decimal
    spread_decay_4h: Ratio
    total_samples: int
    data_hours: Decimal
    # Latest rates at `now` - used when building the Spread VO in phase 2
    latest_long_hourly: Decimal
    latest_short_hourly: Decimal


class PrecomputedSpreads:
    """Spread cache built once from CSV data; queried many times per tick."""

    def __init__(self) -> None:
        self._data: dict[tuple[Symbol, Exchange, Exchange], _SpreadData] = {}
        # Raw per-exchange series, kept for discrete settlement queries where
        # we need the rate at a specific UTC-aligned time on one leg (not an
        # aligned spread). Keyed by (Symbol, Exchange).
        self._raw: dict[tuple[Symbol, Exchange], _RawSeries] = {}

    def pairs_count(self) -> int:
        return len(self._data)

    async def build(
        self,
        *,
        symbols: list[Symbol],
        pairs: list[ExchangePair],
        rate_repo: RateRepository,
        until: datetime,
        lookback_days: int = 14,
    ) -> int:
        """Prefetch all series and build aligned spread data for every combo."""
        # Pass 1: fetch each (sym, exch) once. The same exchange is used in
        # multiple pairs (e.g. aster as long and short); fetching here is
        # idempotent across pairs.
        exchanges_needed: set[Exchange] = set()
        for pair in pairs:
            exchanges_needed.add(pair.long_exchange)
            exchanges_needed.add(pair.short_exchange)

        series_cache: dict[tuple[Symbol, Exchange], list[tuple[datetime, Decimal]]] = {}
        for sym in symbols:
            for exch in exchanges_needed:
                series = await rate_repo.get_series(
                    symbol=sym,
                    exchange=exch,
                    until=until,
                    lookback_days=lookback_days,
                )
                if not series.samples:
                    continue
                # The port returns RateSamples carrying FundingRate VOs; the
                # cache wants raw (timestamp, hourly_rate, interval_hours)
                # tuples, so unpack once here. `.hourly` is the per-hour
                # decimal post-normalization (matching the legacy
                # `get_raw_with_intervals` shape exactly).
                raw_with_iv = [(s.timestamp, s.rate.hourly, s.rate.interval_hours) for s in series.samples]
                series_cache[(sym, exch)] = [(ts, rate) for ts, rate, _iv in raw_with_iv]
                self._raw[(sym, exch)] = _RawSeries(
                    ts=[t.timestamp() for t, _, _ in raw_with_iv],
                    rates=[r for _, r, _ in raw_with_iv],
                    intervals=[iv for _, _, iv in raw_with_iv],
                )

        # Pass 2: align each (sym, pair) and precompute cumulative sums
        count = 0
        for sym in symbols:
            for pair in pairs:
                long_series = series_cache.get((sym, pair.long_exchange))
                short_series = series_cache.get((sym, pair.short_exchange))
                if not long_series or not short_series:
                    continue
                data = _build_aligned(long_series, short_series)
                if data is None:
                    continue
                self._data[(sym, pair.long_exchange, pair.short_exchange)] = data
                count += 1

        logger.info(
            "precomputed_spreads_built",
            combos=count,
            symbols=len(symbols),
            pairs=len(pairs),
            series_fetched=len(series_cache),
        )
        return count

    def query(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        now: datetime,
    ) -> FastRateStats | None:
        """Return rolling stats at `now`. None if no data / too few samples."""
        key = (symbol, pair.long_exchange, pair.short_exchange)
        d = self._data.get(key)
        if d is None:
            return None
        return d.stats_at(now)

    def has(self, symbol: Symbol, pair: ExchangePair) -> bool:
        return (symbol, pair.long_exchange, pair.short_exchange) in self._data

    def rate_at_time(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        at: datetime,
    ) -> Decimal | None:
        """Per-leg rate lookup for discrete settlement accrual."""
        raw = self._raw.get((symbol, exchange))
        if raw is None or not raw.ts:
            return None
        t_f = at.timestamp()
        idx = bisect.bisect_right(raw.ts, t_f) - 1
        if idx < 0:
            return None
        return raw.rates[idx]

    def funding_accel_12h(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        at: datetime,
    ) -> Decimal | None:
        """Per-leg 12h funding-rate acceleration: mean(rates in [at-12h, at])
        - mean(rates in [at-24h, at-12h]). Returns None if either window
        is empty. Used as an entry filter to reject pairs where the
        funding is rapidly diverging (Cohen's d ~-0.93 between spike-class
        and winners on loose-config bt; see scripts/spike_*.py).
        """
        raw = self._raw.get((symbol, exchange))
        if raw is None or not raw.ts:
            return None
        t_now = at.timestamp()
        t_12 = t_now - 12 * 3600
        t_24 = t_now - 24 * 3600

        i_24 = bisect.bisect_left(raw.ts, t_24)
        i_12 = bisect.bisect_left(raw.ts, t_12)
        i_now = bisect.bisect_right(raw.ts, t_now)

        prior_rates = raw.rates[i_24:i_12]
        recent_rates = raw.rates[i_12:i_now]
        if not prior_rates or not recent_rates:
            return None
        prior_mean = sum(prior_rates) / Decimal(len(prior_rates))
        recent_mean = sum(recent_rates) / Decimal(len(recent_rates))
        return recent_mean - prior_mean

    def interval_at_time(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        at: datetime,
    ) -> int:
        """Per-row interval lookup for discrete settlement accrual."""
        raw = self._raw.get((symbol, exchange))
        if raw is None or not raw.ts:
            return 1
        t_f = at.timestamp()
        idx = bisect.bisect_right(raw.ts, t_f) - 1
        if idx < 0:
            return raw.intervals[0] if raw.intervals else 1
        return raw.intervals[idx]


# Internal aligned storage


@dataclass(slots=True)
class _RawSeries:
    """Per-exchange rate series for direct per-leg queries."""

    ts: list[float]  # unix seconds, ascending
    rates: list[Decimal]  # hourly, aligned to ts
    intervals: list[int]  # interval_hours per observation


@dataclass(slots=True)
class _SpreadData:
    """Aligned time series for one (symbol, long_exchange, short_exchange)."""

    ts: list[float]  # unix seconds, ascending
    long_rates: list[Decimal]  # hourly, aligned to ts
    short_rates: list[Decimal]  # hourly, aligned to ts
    spreads: list[Decimal]  # short - long, aligned to ts
    cumsum_spread: list[Decimal]  # len = len(ts) + 1; cumsum_spread[k] = sum of spreads[:k]
    cumsum_positive: list[int]  # same convention; count of positive spreads

    def stats_at(self, now: datetime) -> FastRateStats | None:
        now_ts = now.timestamp()
        cutoff_3d = now_ts - 3 * 86400
        cutoff_7d = now_ts - 7 * 86400
        cutoff_4h = now_ts - 4 * 3600

        iend = bisect.bisect_right(self.ts, now_ts)
        if iend == 0:
            return None

        i_3d = bisect.bisect_left(self.ts, cutoff_3d)
        i_7d = bisect.bisect_left(self.ts, cutoff_7d)
        i_4h = bisect.bisect_left(self.ts, cutoff_4h)

        n_3d = iend - i_3d
        n_7d = iend - i_7d
        if n_3d < 3:
            return None

        # O(1) averages and stability from prefix sums
        sum_3d = self.cumsum_spread[iend] - self.cumsum_spread[i_3d]
        avg_3d = sum_3d / Decimal(n_3d)

        if n_7d > 0:
            sum_7d = self.cumsum_spread[iend] - self.cumsum_spread[i_7d]
            avg_7d = sum_7d / Decimal(n_7d)
        else:
            avg_7d = avg_3d

        pos_3d = self.cumsum_positive[iend] - self.cumsum_positive[i_3d]
        stab_3d = Decimal(pos_3d) / Decimal(n_3d)

        if n_7d > 0:
            pos_7d = self.cumsum_positive[iend] - self.cumsum_positive[i_7d]
            stab_7d = Decimal(pos_7d) / Decimal(n_7d)
        else:
            stab_7d = stab_3d

        data_hours = Decimal(str((self.ts[iend - 1] - self.ts[i_3d]) / 3600)) if iend > i_3d else Decimal(0)

        # Trailing positive streak (from iend-1 backwards within 3d window)
        streak = 0
        for i in range(iend - 1, i_3d - 1, -1):
            if self.spreads[i] > 0:
                streak += 1
            else:
                break
        avg_interval_h_3d = (Decimal(str(now_ts - cutoff_3d)) / Decimal(3600)) / Decimal(max(n_3d, 1))
        streak_hours = Decimal(streak) * avg_interval_h_3d

        # Max consecutive-negative run across 7d window
        max_neg = cur_neg = 0
        for i in range(i_7d, iend):
            if self.spreads[i] <= 0:
                cur_neg += 1
                if cur_neg > max_neg:
                    max_neg = cur_neg
            else:
                cur_neg = 0
        avg_interval_h_7d = Decimal(7 * 24) / Decimal(max(n_7d, 1))
        max_negative_streak_h = Decimal(max_neg) * avg_interval_h_7d

        # 4h spread decay: how far has spread fallen from its 4h peak?
        if i_4h < iend:
            window_4h = self.spreads[i_4h:iend]
            peak_4h = max(window_4h)
            current_sp = window_4h[-1]
            if peak_4h > 0:
                raw_decay = Decimal(1) - (current_sp / peak_4h)
                # Clamp to [0, 1]: decay can exceed 1 if current flipped
                # negative while peak was positive; for Ratio compatibility
                # treat "more than full decay" as full decay.
                if raw_decay < 0:
                    spread_decay_4h = Decimal(0)
                elif raw_decay > 1:
                    spread_decay_4h = Decimal(1)
                else:
                    spread_decay_4h = raw_decay
            else:
                spread_decay_4h = Decimal(0)
        else:
            spread_decay_4h = Decimal(0)

        return FastRateStats(
            avg_spread_apr_3d=AnnualRate(avg_3d * _HOURS_PER_YEAR),
            avg_spread_apr_7d=AnnualRate(avg_7d * _HOURS_PER_YEAR),
            stability_3d=Ratio(stab_3d),
            stability_7d=Ratio(stab_7d),
            streak_hours=streak_hours,
            max_negative_streak_h=max_negative_streak_h,
            spread_decay_4h=Ratio(spread_decay_4h),
            total_samples=n_3d,
            data_hours=data_hours,
            latest_long_hourly=self.long_rates[iend - 1],
            latest_short_hourly=self.short_rates[iend - 1],
        )


def _build_aligned(
    long_series: list[tuple[datetime, Decimal]],
    short_series: list[tuple[datetime, Decimal]],
) -> _SpreadData | None:
    """Build aligned arrays from two independent rate series."""
    long_ts_sec = [t.timestamp() for t, _ in long_series]
    long_rates_list = [r for _, r in long_series]

    ts_arr: list[float] = []
    long_arr: list[Decimal] = []
    short_arr: list[Decimal] = []
    spread_arr: list[Decimal] = []

    for t, sr in short_series:
        ts_f = t.timestamp()
        idx = bisect.bisect_left(long_ts_sec, ts_f)
        best_lr: Decimal | None = None
        best_delta = float(_TOLERANCE_SECONDS)
        for ci in (idx - 1, idx):
            if 0 <= ci < len(long_ts_sec):
                delta = abs(long_ts_sec[ci] - ts_f)
                if delta < best_delta:
                    best_delta = delta
                    best_lr = long_rates_list[ci]
        if best_lr is None:
            continue
        ts_arr.append(ts_f)
        long_arr.append(best_lr)
        short_arr.append(sr)
        spread_arr.append(sr - best_lr)

    if len(spread_arr) < 3:
        return None

    # Prefix sums
    cumsum_s: list[Decimal] = [Decimal(0)]
    cumsum_p: list[int] = [0]
    s_acc = Decimal(0)
    p_acc = 0
    for s in spread_arr:
        s_acc += s
        if s > 0:
            p_acc += 1
        cumsum_s.append(s_acc)
        cumsum_p.append(p_acc)

    return _SpreadData(
        ts=ts_arr,
        long_rates=long_arr,
        short_rates=short_arr,
        spreads=spread_arr,
        cumsum_spread=cumsum_s,
        cumsum_positive=cumsum_p,
    )
