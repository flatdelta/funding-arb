"""GetFundingSnapshotInteractor - derives latest snapshot + 3d-avg per (symbol, exchange)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from api.funding_view.application.ports import FundingReaderPort, SnapshotCachePort
from api.funding_view.domain.views import FundingSnapshotView
from shared.funding_math import PERIODS_8H_PER_YEAR


# 8h->APR factor - single-sourced with the bot domain via the shared leaf so
# the dashboard APR can't drift from FundingRate.apr.
_DEFAULT_AVG_WINDOW_HOURS = 72


class GetFundingSnapshotInteractor:
    def __init__(
        self,
        reader: FundingReaderPort,
        cache: SnapshotCachePort | None = None,
    ) -> None:
        self._reader = reader
        self._cache = cache

    def current_id(
        self,
        symbols: Iterable[str] | None = None,
        exchanges: Iterable[str] | None = None,
        avg_window_hours: int = _DEFAULT_AVG_WINDOW_HOURS,
    ) -> str | None:
        """Stable hash of the inputs that determine ``execute``'s output."""
        if self._cache is None:
            return None
        return self._cache.current_id(
            symbols=symbols,
            exchanges=exchanges,
            avg_window_hours=avg_window_hours,
        )

    def execute(
        self,
        symbols: Iterable[str] | None = None,
        exchanges: Iterable[str] | None = None,
        avg_window_hours: int = _DEFAULT_AVG_WINDOW_HOURS,
        now: datetime | None = None,
    ) -> list[FundingSnapshotView]:
        # ``now`` is only injected by tests, where the cache would otherwise
        # mask the seeded fixture. Skip the cache whenever a clock override is
        # supplied so unit tests stay deterministic.
        cache_key = None
        if self._cache is not None and now is None:
            cache_key, hit = self._cache.get(
                symbols=symbols,
                exchanges=exchanges,
                avg_window_hours=avg_window_hours,
            )
            if hit is not None:  # pragma: no cover - cache-hit fast path; reader-bypass tested instead
                return hit

        anchor = now if now is not None else datetime.now(UTC)
        cutoff = anchor - timedelta(hours=avg_window_hours)
        aggregates = self._reader.read_aggregates_since(cutoff)

        sym_set = frozenset(symbols) if symbols else None
        ex_set = frozenset(exchanges) if exchanges else None

        out = [
            FundingSnapshotView(
                timestamp=a.timestamp,
                symbol=a.symbol,
                exchange=a.exchange,
                rate=a.rate_latest,
                rate_8h=a.rate_8h_latest,
                interval_hours=a.interval_hours_latest,
                predicted_rate=a.predicted_rate_latest,
                avg_3d_apr=a.avg_rate_8h * PERIODS_8H_PER_YEAR,
                samples_3d=a.samples,
                avg_rate_8h=a.avg_rate_8h,
                first_timestamp=a.first_timestamp,
            )
            for a in aggregates
            if (sym_set is None or a.symbol in sym_set) and (ex_set is None or a.exchange in ex_set)
        ]

        if self._cache is not None and cache_key is not None:
            self._cache.put(cache_key, out)
        return out
