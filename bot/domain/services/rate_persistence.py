"""Given two RateSeries (one per leg) and a current timestamp, computes all the rolling statistics
needed for PairStats. Pure function; no I/O, no state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

import numpy as np

from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.percentages import AnnualRate, Ratio


# Hourly-rate-to-APR conversion: 24 * 365 = 8760 periods per year. Equivalent
# to the legacy `* 8760 * 100` formula (we keep it as a fraction, i.e. no `*
# 100`).
_HOURS_PER_YEAR: Decimal = Decimal(8760)


@dataclass(frozen=True, slots=True)
class RateStatistics:
    """Output of RatePersistenceService: the rate-related subset of PairStats. The caller (a use-case)
    assembles the full PairStats from this plus non-rate inputs (prices, liquidity, entry_basis).
    """

    avg_spread_apr_3d: AnnualRate
    avg_spread_apr_7d: AnnualRate
    stability_3d: Ratio
    stability_7d: Ratio
    current_spread: CurrentSpread | None  # forward; see below
    streak_hours: Decimal
    max_negative_streak_h: Decimal
    spread_decay_4h: Ratio
    total_samples: int
    data_hours: Decimal


@dataclass(frozen=True, slots=True)
class CurrentSpread:
    """The most recent observed spread (hourly), tagged with its timestamp."""

    hourly: Decimal
    timestamp: datetime

    @property
    def apr(self) -> AnnualRate:  # pragma: no cover - convenience getter
        return AnnualRate(self.hourly * _HOURS_PER_YEAR)


class RatePersistenceService:
    """Stateless computation of rate statistics for a hedged pair."""

    # Time constants. Exposed as class-level so tests can override if needed.
    LOOKBACK_3D = timedelta(days=3)
    LOOKBACK_7D = timedelta(days=7)
    LOOKBACK_4H = timedelta(hours=4)
    NEAREST_TOLERANCE_HOURS = 2
    MIN_SAMPLES_REQUIRED = 3  # below this, statistics are unstable -> None

    def compute(
        self,
        *,
        long_series: RateSeries,
        short_series: RateSeries,
        now: datetime,
    ) -> RateStatistics | None:
        """Compute rate statistics from two aligned series."""
        if (
            long_series._ts_ns is not None
            and long_series._hourly_f64 is not None
            and short_series._ts_ns is not None
            and short_series._hourly_f64 is not None
        ):
            return self._compute_numpy(
                long_series=long_series,
                short_series=short_series,
                now=now,
            )
        cutoff_7d = now - self.LOOKBACK_7D
        cutoff_3d = now - self.LOOKBACK_3D
        cutoff_4h = now - self.LOOKBACK_4H

        # Pair each short-leg sample with the nearest long-leg sample in time.
        spreads_3d: list[Decimal] = []
        spreads_3d_ts: list[datetime] = []
        spreads_7d: list[Decimal] = []
        latest_spread: tuple[Decimal, datetime] | None = None

        for s_sample in short_series.in_range(start=cutoff_7d, end=now):
            long_sample = long_series.nearest_within(
                s_sample.timestamp,
                tolerance_hours=self.NEAREST_TOLERANCE_HOURS,
            )
            if long_sample is None:
                continue

            spread = s_sample.rate.hourly - long_sample.rate.hourly  # positive = we earn

            spreads_7d.append(spread)
            if s_sample.timestamp >= cutoff_3d:
                spreads_3d.append(spread)
                spreads_3d_ts.append(s_sample.timestamp)
                latest_spread = (spread, s_sample.timestamp)

        if len(spreads_3d) < self.MIN_SAMPLES_REQUIRED:
            return None

        avg_3d = _mean(spreads_3d)
        avg_7d = _mean(spreads_7d)
        stab_3d = Ratio(_fraction_positive(spreads_3d))
        stab_7d = Ratio(_fraction_positive(spreads_7d))

        streak_hours = self._compute_streak_hours(
            spreads_3d=spreads_3d,
            window=self.LOOKBACK_3D,
        )
        max_neg_streak_h = self._compute_max_negative_streak_hours(
            spreads_7d=spreads_7d,
            window=self.LOOKBACK_7D,
        )
        decay_4h = self._compute_spread_decay_4h(
            spreads_3d=spreads_3d,
            timestamps_3d=spreads_3d_ts,
            cutoff_4h=cutoff_4h,
        )
        data_hours = self._compute_data_hours(spreads_3d_ts)

        current_spread = None
        if latest_spread is not None:  # pragma: no cover - latest-spread always present when MIN_SAMPLES_REQUIRED met
            current_spread = CurrentSpread(hourly=latest_spread[0], timestamp=latest_spread[1])

        return RateStatistics(
            avg_spread_apr_3d=AnnualRate(avg_3d * _HOURS_PER_YEAR),
            avg_spread_apr_7d=AnnualRate(avg_7d * _HOURS_PER_YEAR),
            stability_3d=stab_3d,
            stability_7d=stab_7d,
            current_spread=current_spread,
            streak_hours=streak_hours,
            max_negative_streak_h=max_neg_streak_h,
            spread_decay_4h=decay_4h,
            total_samples=len(spreads_7d),
            data_hours=data_hours,
        )

    def _compute_numpy(
        self,
        *,
        long_series: RateSeries,
        short_series: RateSeries,
        now: datetime,
    ) -> RateStatistics | None:
        """Numpy-vectorized equivalent of compute()."""
        long_ts_ns_full = long_series._ts_ns
        long_hourly_f64_full = long_series._hourly_f64
        short_ts_ns_full = short_series._ts_ns
        short_hourly_f64_full = short_series._hourly_f64

        cutoff_7d_ns = int(now.timestamp() * 1e9) - int(self.LOOKBACK_7D.total_seconds() * 1e9)
        cutoff_3d_ns = int(now.timestamp() * 1e9) - int(self.LOOKBACK_3D.total_seconds() * 1e9)
        cutoff_4h_ns = int(now.timestamp() * 1e9) - int(self.LOOKBACK_4H.total_seconds() * 1e9)
        now_ns = int(now.timestamp() * 1e9)
        tol_ns = self.NEAREST_TOLERANCE_HOURS * 3600 * 1_000_000_000

        # Slice short series to [cutoff_7d, now]
        s_lo = int(np.searchsorted(short_ts_ns_full, cutoff_7d_ns, side="left"))
        s_hi = int(np.searchsorted(short_ts_ns_full, now_ns, side="right"))
        if s_lo >= s_hi or long_ts_ns_full.size == 0:  # pragma: no cover - empty-window guard
            return None
        short_ts_ns = short_ts_ns_full[s_lo:s_hi]
        short_hourly = short_hourly_f64_full[s_lo:s_hi]

        # Per short timestamp, find nearest long timestamp within tolerance.
        # searchsorted with side='left' returns the index where each short_ts
        # would be inserted to keep long_ts sorted; the nearest sample is at
        # either `insertion` or `insertion - 1`. Clamp + compare gives the min.
        insertion = np.searchsorted(long_ts_ns_full, short_ts_ns, side="left")
        right_idx = np.minimum(insertion, long_ts_ns_full.size - 1)
        left_idx = np.maximum(insertion - 1, 0)

        left_diff = np.abs(long_ts_ns_full[left_idx] - short_ts_ns)
        right_diff = np.abs(long_ts_ns_full[right_idx] - short_ts_ns)
        pick_left = left_diff <= right_diff
        nearest_idx = np.where(pick_left, left_idx, right_idx)
        nearest_diff = np.where(pick_left, left_diff, right_diff)

        within_tol = nearest_diff <= tol_ns
        if not np.any(within_tol):  # pragma: no cover - no-overlap guard
            return None

        # Aligned arrays, 7d window
        spreads_7d = short_hourly[within_tol] - long_hourly_f64_full[nearest_idx[within_tol]]
        ts_7d_ns = short_ts_ns[within_tol]

        # 3d subset
        is_3d = ts_7d_ns >= cutoff_3d_ns
        spreads_3d = spreads_7d[is_3d]
        ts_3d_ns = ts_7d_ns[is_3d]
        if spreads_3d.size < self.MIN_SAMPLES_REQUIRED:
            return None

        avg_3d = float(spreads_3d.mean())
        avg_7d = float(spreads_7d.mean())
        stab_3d_f = float((spreads_3d > 0).mean())
        stab_7d_f = float((spreads_7d > 0).mean())

        # streak_hours: trailing positive run scaled by avg interval over 3d window
        positives_3d = spreads_3d > 0
        if positives_3d[-1]:
            # Number of trailing Trues = number of elements until the first
            # False scanning backwards. If all are True the entire array is the
            # streak.
            non_positive_idx_rev = np.flatnonzero(~positives_3d[::-1])
            streak = int(non_positive_idx_rev[0]) if non_positive_idx_rev.size else int(spreads_3d.size)
        else:
            streak = 0
        total_3d_h = self.LOOKBACK_3D.total_seconds() / 3600.0
        avg_interval_3d = total_3d_h / spreads_3d.size
        streak_hours = streak * avg_interval_3d

        # max_negative_streak_h: longest run of <= 0 in 7d
        non_positive_7d = spreads_7d <= 0
        if not np.any(non_positive_7d):
            max_neg = 0
        else:
            # Run-length via diff on a padded int array.
            padded = np.concatenate(([0], non_positive_7d.astype(np.int8), [0]))
            diff = np.diff(padded)
            starts = np.flatnonzero(diff == 1)
            ends = np.flatnonzero(diff == -1)
            max_neg = int((ends - starts).max()) if starts.size else 0
        total_7d_h = self.LOOKBACK_7D.total_seconds() / 3600.0
        avg_interval_7d = total_7d_h / max(spreads_7d.size, 1)
        max_neg_streak_h = max_neg * avg_interval_7d

        # spread_decay_4h: 1 - latest/peak in 4h window (subset of 3d samples)
        in_4h = ts_3d_ns >= cutoff_4h_ns
        if not np.any(in_4h):  # pragma: no cover - empty-4h-window guard
            decay_f = 0.0
        else:
            recent = spreads_3d[in_4h]
            peak = float(recent.max())
            if peak <= 0:  # pragma: no cover - non-positive peak guard
                decay_f = 0.0
            else:
                latest = float(recent[-1])
                decay_f = 1.0 - latest / peak
                if decay_f < 0:  # pragma: no cover - clamp guard
                    decay_f = 0.0
                elif decay_f > 1:  # pragma: no cover - clamp guard
                    decay_f = 1.0

        # data_hours over 3d window (timestamp span)
        if ts_3d_ns.size < 2:  # pragma: no cover - single-sample guard
            data_hours_f = 0.0
        else:
            span_ns = int(ts_3d_ns[-1]) - int(ts_3d_ns[0])
            data_hours_f = span_ns / 3_600_000_000_000.0

        # Latest spread (used as current_spread in PairStats)
        latest_spread_hourly = float(spreads_3d[-1])
        latest_ts_ns = int(ts_3d_ns[-1])
        latest_ts = datetime.fromtimestamp(latest_ts_ns / 1e9, tz=now.tzinfo)

        return RateStatistics(
            avg_spread_apr_3d=AnnualRate(Decimal(repr(avg_3d)) * _HOURS_PER_YEAR),
            avg_spread_apr_7d=AnnualRate(Decimal(repr(avg_7d)) * _HOURS_PER_YEAR),
            stability_3d=Ratio(Decimal(repr(stab_3d_f))),
            stability_7d=Ratio(Decimal(repr(stab_7d_f))),
            current_spread=CurrentSpread(
                hourly=Decimal(repr(latest_spread_hourly)),
                timestamp=latest_ts,
            ),
            streak_hours=Decimal(repr(streak_hours)),
            max_negative_streak_h=Decimal(repr(max_neg_streak_h)),
            spread_decay_4h=Ratio(Decimal(repr(decay_f))),
            total_samples=int(spreads_7d.size),
            data_hours=Decimal(repr(data_hours_f)),
        )

    # component helpers (static-like for testability)

    def _compute_streak_hours(
        self,
        *,
        spreads_3d: list[Decimal],
        window: timedelta,
    ) -> Decimal:
        """Count the trailing consecutive positive spreads and scale by avg interval."""
        streak = 0
        for s in reversed(spreads_3d):
            if s > 0:
                streak += 1
            else:
                break
        if len(spreads_3d) <= 1:  # pragma: no cover - guarded earlier by MIN_SAMPLES_REQUIRED
            return Decimal(0)
        total_span_h = Decimal(window.total_seconds()) / Decimal(3600)
        avg_interval = total_span_h / Decimal(len(spreads_3d))
        return Decimal(streak) * avg_interval

    def _compute_max_negative_streak_hours(
        self,
        *,
        spreads_7d: list[Decimal],
        window: timedelta,
    ) -> Decimal:
        """Longest consecutive non-positive run in the 7d window, scaled to hours."""
        max_neg = 0
        current_neg = 0
        for s in spreads_7d:
            if s <= 0:  # pragma: no cover - non-positive spread branch (run-tracking)
                current_neg += 1
                if current_neg > max_neg:
                    max_neg = current_neg
            else:
                current_neg = 0
        total_h = Decimal(window.total_seconds()) / Decimal(3600)
        avg_interval = total_h / Decimal(max(len(spreads_7d), 1))
        return Decimal(max_neg) * avg_interval

    def _compute_spread_decay_4h(
        self,
        *,
        spreads_3d: list[Decimal],
        timestamps_3d: list[datetime],
        cutoff_4h: datetime,
    ) -> Ratio:
        """Return 1 - (latest / peak) over the last 4 hours, clamped to [0, 1]. Zero decay if no
        samples in the window or peak <= 0.
        """
        recent = [s for s, t in zip(spreads_3d, timestamps_3d, strict=False) if t >= cutoff_4h]
        if not recent:  # pragma: no cover - empty-window guard
            return Ratio.zero()
        peak = max(recent)
        if peak <= 0:  # pragma: no cover - non-positive peak guard
            return Ratio.zero()
        latest = recent[-1]
        decay = Decimal(1) - (latest / peak)
        if decay < 0:  # pragma: no cover - clamp branch
            decay = Decimal(0)
        elif decay > 1:  # pragma: no cover - clamp branch when latest is negative
            decay = Decimal(1)
        return Ratio(decay)

    def _compute_data_hours(self, timestamps_3d: list[datetime]) -> Decimal:
        if len(timestamps_3d) < 2:  # pragma: no cover - guarded earlier by MIN_SAMPLES_REQUIRED
            return Decimal(0)
        span_s = (timestamps_3d[-1] - timestamps_3d[0]).total_seconds()
        return Decimal(span_s) / Decimal(3600)


# small helpers


def _mean(xs: list[Decimal]) -> Decimal:
    if not xs:  # pragma: no cover - guarded by MIN_SAMPLES_REQUIRED at the call sites
        return Decimal(0)
    return sum(xs, start=Decimal(0)) / Decimal(len(xs))


def _fraction_positive(xs: list[Decimal]) -> Decimal:
    if not xs:  # pragma: no cover - guarded by MIN_SAMPLES_REQUIRED at the call sites
        return Decimal(0)
    positives = sum(1 for x in xs if x > 0)
    return Decimal(positives) / Decimal(len(xs))
