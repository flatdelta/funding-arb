"""What the daemon has collected from each venue."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest

from api.funding_view.application.interactors.get_snapshot import GetFundingSnapshotInteractor
from api.funding_view.application.interactors.get_venue_coverage import GetVenueCoverageInteractor
from api.funding_view.domain.views import FundingAggregate


NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class _Reader:
    def __init__(self, aggregates: list[FundingAggregate]) -> None:
        self._aggregates = aggregates

    def read_aggregates_since(self, since: datetime) -> list[FundingAggregate]:
        return self._aggregates


class _Prices:
    def latest(self) -> Mapping[tuple[str, str], float]:
        return {("okx", "AUSDT"): 1.0, ("okx", "OLDUSDT"): 1.0, ("gate", "BUSDT"): 1.0}


def _aggregate(symbol: str, exchange: str, *, age_min: int = 5, history_h: float = 2) -> FundingAggregate:
    return FundingAggregate(
        timestamp=NOW - timedelta(minutes=age_min),
        symbol=symbol,
        exchange=exchange,
        rate_latest=0.0,
        rate_8h_latest=0.0,
        interval_hours_latest=8,
        predicted_rate_latest=None,
        avg_rate_8h=0.0,
        samples=8,
        first_timestamp=NOW - timedelta(hours=history_h),
    )


def _interactor(aggregates: list[FundingAggregate]) -> GetVenueCoverageInteractor:
    return GetVenueCoverageInteractor(GetFundingSnapshotInteractor(_Reader(aggregates)), _Prices())


def test_current_priced_and_stopped_markets_are_counted_per_venue() -> None:
    aster, okx = _interactor(
        [
            _aggregate("AUSDT", "okx", history_h=70),
            _aggregate("BUSDT", "okx"),  # its price is known on gate only
            _aggregate("OLDUSDT", "okx", age_min=46),
            _aggregate("AUSDT", "aster", age_min=300),
        ]
    ).execute(now=NOW)
    assert (okx.exchange, okx.is_dex, okx.markets, okx.priced, okx.stopped) == ("okx", False, 2, 1, 1)
    assert okx.last_sample == NOW - timedelta(minutes=5)
    assert okx.history_hours == pytest.approx(70)
    # A venue that went quiet stays in the list, with nothing current.
    assert (aster.exchange, aster.is_dex, aster.markets, aster.stopped) == ("aster", True, 0, 1)


def test_the_wall_clock_is_the_default_and_a_stranger_is_not_a_dex() -> None:
    [venue] = _interactor([_aggregate("AUSDT", "nowhere")]).execute()
    assert venue.is_dex is False
    assert venue.history_hours > 0
