"""Numerical parity: vectorized vs Decimal path of RatePersistenceService."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np

from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol


NOW = datetime(2026, 5, 16, 12, 0, tzinfo=UTC)


def _make_series(
    *,
    venue: str,
    rates_per_hour: list[tuple[int, str]],
    interval_hours: int = 1,
    with_numpy: bool,
) -> RateSeries:
    """Build a RateSeries from (hours_before_now, rate_str) tuples."""
    samples = tuple(
        RateSample(
            timestamp=NOW - timedelta(hours=h),
            rate=FundingRate(Decimal(r) * Decimal(interval_hours), interval_hours),
        )
        for h, r in rates_per_hour
    )
    samples = tuple(sorted(samples, key=lambda s: s.timestamp))
    timestamps = tuple(s.timestamp for s in samples)
    hourly_rates = tuple(s.rate.hourly for s in samples)
    if with_numpy:
        ts_ns = np.fromiter(
            (int(t.timestamp() * 1e9) for t in timestamps),
            dtype=np.int64,
            count=len(timestamps),
        )
        hourly_f64 = np.fromiter(
            (float(r) for r in hourly_rates),
            dtype=np.float64,
            count=len(hourly_rates),
        )
        return RateSeries._from_sorted_unchecked(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange(venue),
            samples=samples,
            timestamps=timestamps,
            hourly_rates=hourly_rates,
            ts_ns=ts_ns,
            hourly_f64=hourly_f64,
        )
    return RateSeries(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange(venue),
        samples=samples,
    )


def _close(a: Decimal, b: Decimal, *, tol: Decimal = Decimal("1e-9")) -> bool:
    return abs(a - b) <= tol


def _stats_close(s_dec, s_np) -> None:
    """Assert two RateStatistics agree (allowing float64 rounding)."""
    assert _close(s_dec.avg_spread_apr_3d.as_percent, s_np.avg_spread_apr_3d.as_percent, tol=Decimal("1e-6"))
    assert _close(s_dec.avg_spread_apr_7d.as_percent, s_np.avg_spread_apr_7d.as_percent, tol=Decimal("1e-6"))
    assert _close(s_dec.stability_3d.fraction, s_np.stability_3d.fraction, tol=Decimal("1e-9"))
    assert _close(s_dec.stability_7d.fraction, s_np.stability_7d.fraction, tol=Decimal("1e-9"))
    assert _close(s_dec.streak_hours, s_np.streak_hours, tol=Decimal("1e-6"))
    assert _close(s_dec.max_negative_streak_h, s_np.max_negative_streak_h, tol=Decimal("1e-6"))
    assert _close(s_dec.spread_decay_4h.fraction, s_np.spread_decay_4h.fraction, tol=Decimal("1e-9"))
    assert s_dec.total_samples == s_np.total_samples
    assert _close(s_dec.data_hours, s_np.data_hours, tol=Decimal("1e-6"))
    assert (s_dec.current_spread is None) == (s_np.current_spread is None)
    if s_dec.current_spread is not None:
        assert _close(s_dec.current_spread.hourly, s_np.current_spread.hourly, tol=Decimal("1e-9"))
        assert s_dec.current_spread.timestamp == s_np.current_spread.timestamp


class TestPerfectlyAlignedSeries:
    def test_constant_positive_spread(self) -> None:
        """7 days of long=0.00005, short=0.0001 -> spread=0.00005 every hour."""
        long_data = [(h, "0.00005") for h in range(168)]
        short_data = [(h, "0.0001") for h in range(168)]
        svc = RatePersistenceService()

        s_dec = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=False),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=False),
            now=NOW,
        )
        s_np = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=True),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=True),
            now=NOW,
        )

        assert s_dec is not None and s_np is not None
        _stats_close(s_dec, s_np)
        # Sanity: stability should be 100% (all positive spreads)
        assert s_np.stability_3d.fraction == Decimal(1)
        assert s_np.stability_7d.fraction == Decimal(1)

    def test_mixed_sign_spreads(self) -> None:
        """Alternating-sign spreads exercise streak + max-neg-streak paths."""
        long_data = [(h, "0.0001") for h in range(168)]
        # short rates oscillate around long -> alternating spread signs
        short_data = [(h, "0.00015" if h % 2 == 0 else "0.00005") for h in range(168)]
        svc = RatePersistenceService()

        s_dec = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=False),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=False),
            now=NOW,
        )
        s_np = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=True),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=True),
            now=NOW,
        )
        assert s_dec is not None and s_np is not None
        _stats_close(s_dec, s_np)


class TestOffGridNearestWithin:
    """Short timestamps not exactly aligned with long - nearest-within picks neighbour."""

    def test_short_offset_30min(self) -> None:
        long_data = [(h, "0.00005") for h in range(168)]
        # Shift short by 0.5h so each short sample sits between two long samples;
        # nearest-within picks one of them.
        short_data = [(h_idx, "0.0001") for h_idx in range(168)]
        svc = RatePersistenceService()

        def _shifted(with_numpy: bool) -> RateSeries:
            samples = tuple(
                RateSample(
                    timestamp=NOW - timedelta(hours=h, minutes=30),
                    rate=FundingRate(Decimal("0.0001"), 1),
                )
                for h, _ in short_data
            )
            samples = tuple(sorted(samples, key=lambda s: s.timestamp))
            ts = tuple(s.timestamp for s in samples)
            hr = tuple(s.rate.hourly for s in samples)
            if with_numpy:
                ts_ns = np.fromiter(
                    (int(t.timestamp() * 1e9) for t in ts),
                    dtype=np.int64,
                    count=len(ts),
                )
                hf = np.fromiter(
                    (float(r) for r in hr),
                    dtype=np.float64,
                    count=len(hr),
                )
                return RateSeries._from_sorted_unchecked(
                    symbol=Symbol("BTCUSDT"),
                    exchange=Exchange("aster"),
                    samples=samples,
                    timestamps=ts,
                    hourly_rates=hr,
                    ts_ns=ts_ns,
                    hourly_f64=hf,
                )
            return RateSeries(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("aster"),
                samples=samples,
            )

        s_dec = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=False),
            short_series=_shifted(with_numpy=False),
            now=NOW,
        )
        s_np = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=True),
            short_series=_shifted(with_numpy=True),
            now=NOW,
        )
        assert s_dec is not None and s_np is not None
        _stats_close(s_dec, s_np)


class TestSparseShort:
    """Short series with sparse samples - many no-match cases."""

    def test_sparse_short_4h_cadence(self) -> None:
        long_data = [(h, "0.00005") for h in range(168)]
        # 4h short cadence, but offset enough that some fall outside 2h tolerance
        short_data = [(h, "0.00012") for h in range(0, 168, 4)]
        svc = RatePersistenceService()

        s_dec = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=False),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=False),
            now=NOW,
        )
        s_np = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=True),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=True),
            now=NOW,
        )
        assert s_dec is not None and s_np is not None
        _stats_close(s_dec, s_np)


class TestSubMinSamples:
    """Series too short for stats - both paths return None."""

    def test_below_min_samples_returns_none(self) -> None:
        long_data = [(h, "0.00005") for h in range(2)]
        short_data = [(h, "0.0001") for h in range(2)]
        svc = RatePersistenceService()

        s_dec = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=False),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=False),
            now=NOW,
        )
        s_np = svc.compute(
            long_series=_make_series(venue="binance", rates_per_hour=long_data, with_numpy=True),
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=True),
            now=NOW,
        )
        assert s_dec is None and s_np is None


class TestEmptyLongSeries:
    """Empty long series -> both paths return None."""

    def test_empty_long(self) -> None:
        short_data = [(h, "0.0001") for h in range(168)]
        svc = RatePersistenceService()
        empty_long = RateSeries.empty(symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"))
        # The empty series has _ts_ns=None, so compute() falls into the Decimal
        # path.
        s_dec = svc.compute(
            long_series=empty_long,
            short_series=_make_series(venue="aster", rates_per_hour=short_data, with_numpy=False),
            now=NOW,
        )
        assert s_dec is None
