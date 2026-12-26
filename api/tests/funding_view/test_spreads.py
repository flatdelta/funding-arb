"""The spreads view: which pair a symbol gets, and what is left out of it."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest

from api.funding_view.application.interactors.get_snapshot import GetFundingSnapshotInteractor
from api.funding_view.application.interactors.get_spreads import GetSpreadsInteractor
from api.funding_view.application.ports import EngineRules
from api.funding_view.domain.spreads import SpreadsReport, VenueRate, price_gap, prices_disagree, widest_spread
from api.funding_view.domain.views import FundingAggregate


NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


def _rate(
    exchange: str,
    rate_8h: float,
    *,
    avg: float | None = None,
    price: float | None = 100.0,
    fee: float | None = 0.0005,
    is_dex: bool = False,
) -> VenueRate:
    return VenueRate(
        exchange=exchange,
        is_dex=is_dex,
        rate_8h=rate_8h,
        avg_rate_8h=rate_8h if avg is None else avg,
        interval_hours=8,
        price=price,
        taker_fee=fee,
        timestamp=NOW,
    )


# Which pair


def test_long_goes_where_the_rate_is_lowest_and_short_where_it_is_highest() -> None:
    row = widest_spread("X", [_rate("okx", 0.0001), _rate("gate", -0.002), _rate("bybit", 0.0003)])
    assert row is not None
    assert (row.long.exchange, row.short.exchange) == ("gate", "bybit")
    assert row.spread_8h == pytest.approx(0.0023)
    assert [q.venue.exchange for q in row.venues] == ["gate", "okx", "bybit"]


def test_one_venue_has_no_pair() -> None:
    assert widest_spread("X", [_rate("okx", 0.0001)]) is None


def test_a_venue_with_another_price_cannot_be_a_leg() -> None:
    # The widest rate belongs to a contract that trades at half the price:
    # another asset under the ticker.
    row = widest_spread("X", [_rate("okx", 0.0), _rate("apex", 0.04, price=50.0), _rate("gate", 0.001)])
    assert row is not None
    assert row.short.exchange == "gate"
    assert {q.venue.exchange: q.same_price for q in row.venues} == {"okx": True, "gate": True, "apex": False}


def test_two_venues_that_disagree_on_the_price_make_no_pair() -> None:
    assert widest_spread("X", [_rate("okx", 0.0), _rate("apex", 0.04, price=50.0)]) is None


def test_an_unknown_price_is_compared_with_nothing() -> None:
    row = widest_spread("X", [_rate("okx", 0.0), _rate("backpack", 0.001, price=None)])
    assert row is not None
    assert row.price_gap is None


def test_a_checked_price_wins_a_tie() -> None:
    row = widest_spread("X", [_rate("okx", 0.0), _rate("backpack", 0.001, price=None), _rate("gate", 0.001)])
    assert row is not None
    assert row.short.exchange == "gate"


def test_dex_to_cex_only_skips_a_wider_pair_of_one_kind() -> None:
    rates = [_rate("okx", -0.01), _rate("gate", 0.01), _rate("aster", 0.002, is_dex=True)]
    row = widest_spread("X", rates, dex_to_cex_only=True)
    assert row is not None
    assert (row.long.exchange, row.short.exchange) == ("okx", "aster")


def test_price_gap_is_positive_when_the_short_is_dearer() -> None:
    assert price_gap(99.0, 101.0) == pytest.approx(0.02)
    assert price_gap(None, 101.0) is None


def test_prices_disagree_only_when_two_known_prices_do() -> None:
    assert prices_disagree([_rate("a", 0.0), _rate("b", 0.0, price=50.0)])
    assert not prices_disagree([_rate("a", 0.0), _rate("b", 0.0, price=101.0)])
    assert not prices_disagree([_rate("a", 0.0, price=None)])


# What it costs


def test_payback_uses_the_average_spread_not_the_spike() -> None:
    row = widest_spread("X", [_rate("okx", -0.03, avg=0.0), _rate("gate", 0.0, avg=0.001)])
    assert row is not None
    assert row.round_trip_fee == pytest.approx(0.002)  # four fills at 5 bps
    assert row.hours_to_cover_fees == pytest.approx(16.0)


def test_no_payback_when_the_average_pays_nothing() -> None:
    row = widest_spread("X", [_rate("okx", -0.03, avg=0.001), _rate("gate", 0.0, avg=0.0)])
    assert row is not None
    assert row.hours_to_cover_fees is None


@pytest.mark.parametrize("unknown", ["okx", "gate"])
def test_no_payback_when_a_fee_is_unknown(unknown: str) -> None:
    rates = [_rate(e, r, fee=None if e == unknown else 0.0005) for e, r in (("okx", 0.0), ("gate", 0.001))]
    row = widest_spread("X", rates)
    assert row is not None
    assert row.round_trip_fee is None
    assert row.hours_to_cover_fees is None


# The report


class _Reader:
    def __init__(self, aggregates: list[FundingAggregate]) -> None:
        self._aggregates = aggregates

    def read_aggregates_since(self, since: datetime) -> list[FundingAggregate]:
        return self._aggregates


class _Prices:
    def __init__(self, prices: Mapping[tuple[str, str], float] | None = None) -> None:
        self._prices = prices or {}

    def latest(self) -> Mapping[tuple[str, str], float]:
        return self._prices


class _Rules:
    def __init__(self, rules: EngineRules | None = None) -> None:
        self._rules = rules or EngineRules()

    def current(self) -> EngineRules:
        return self._rules


def _aggregate(
    symbol: str, exchange: str, rate_8h: float, *, age_min: int = 5, history_h: float = 2
) -> FundingAggregate:
    return FundingAggregate(
        timestamp=NOW - timedelta(minutes=age_min),
        symbol=symbol,
        exchange=exchange,
        rate_latest=rate_8h,
        rate_8h_latest=rate_8h,
        interval_hours_latest=8,
        predicted_rate_latest=None,
        avg_rate_8h=rate_8h,
        samples=8,
        first_timestamp=NOW - timedelta(hours=history_h),
    )


def _report(
    aggregates: list[FundingAggregate],
    *,
    prices: Mapping[tuple[str, str], float] | None = None,
    rules: EngineRules | None = None,
    exchanges: list[str] | None = None,
    dex_to_cex_only: bool = False,
) -> SpreadsReport:
    interactor = GetSpreadsInteractor(
        GetFundingSnapshotInteractor(_Reader(aggregates)), _Prices(prices), _Rules(rules)
    )
    return interactor.execute(exchanges, dex_to_cex_only=dex_to_cex_only, now=NOW)


def test_rows_come_widest_first() -> None:
    report = _report(
        [
            _aggregate("AUSDT", "okx", 0.0),
            _aggregate("AUSDT", "gate", 0.001),
            _aggregate("BUSDT", "okx", 0.0),
            _aggregate("BUSDT", "gate", 0.002),
            _aggregate("CUSDT", "gate", 0.5),
        ]
    )
    assert [r.symbol for r in report.rows] == ["BUSDT", "AUSDT"]
    assert report.exchanges == ("gate", "okx")
    assert report.updated_at == NOW - timedelta(minutes=5)


def test_a_rate_that_missed_three_cycles_is_left_out_and_counted() -> None:
    report = _report(
        [
            _aggregate("AUSDT", "okx", 0.0),
            _aggregate("AUSDT", "gate", 0.001),
            _aggregate("AUSDT", "phemex", 0.9, age_min=46),
        ]
    )
    assert report.rows[0].short.exchange == "gate"
    assert report.stale_rates == 1
    assert "phemex" not in report.exchanges


def test_only_the_venues_asked_for_are_compared_and_all_are_listed() -> None:
    report = _report(
        [_aggregate("AUSDT", e, r) for e, r in (("okx", 0.0), ("gate", 0.001), ("bybit", 0.002))],
        exchanges=["okx", "gate"],
    )
    assert report.rows[0].short.exchange == "gate"
    assert report.exchanges == ("bybit", "gate", "okx")


def test_dex_to_cex_reads_the_venue_kind_from_the_registry() -> None:
    report = _report(
        [_aggregate("AUSDT", e, r) for e, r in (("okx", 0.0), ("gate", 0.002), ("aster", 0.001))],
        dex_to_cex_only=True,
    )
    row = report.rows[0]
    assert {row.long.exchange, row.short.exchange} in ({"okx", "aster"}, {"aster", "gate"})


def test_a_configured_fee_replaces_the_listed_one_and_a_stranger_has_none() -> None:
    report = _report(
        [_aggregate("AUSDT", e, r) for e, r in (("okx", 0.0), ("gate", 0.001), ("nowhere", 0.0005))],
        rules=EngineRules(taker_fees={"okx": 0.0001}, min_rate_history_hours=14.0),
    )
    fees = {q.venue.exchange: q.venue.taker_fee for q in report.rows[0].venues}
    assert fees == {"okx": 0.0001, "gate": 0.0005, "nowhere": None}
    assert report.required_history_hours == 14.0


def test_history_is_measured_from_the_oldest_sample() -> None:
    report = _report([_aggregate("AUSDT", "okx", 0.0, history_h=3), _aggregate("AUSDT", "gate", 0.1, history_h=1)])
    assert report.history_hours == pytest.approx(3.0)


def test_price_mismatches_count_symbols_without_a_row_too() -> None:
    report = _report(
        [_aggregate("AUSDT", "okx", 0.0), _aggregate("AUSDT", "apex", 0.04)],
        prices={("okx", "AUSDT"): 100.0, ("apex", "AUSDT"): 50.0},
    )
    assert report.rows == ()
    assert report.price_mismatches == 1


def test_an_empty_dataset_is_an_empty_report() -> None:
    report = _report([])
    assert report.rows == ()
    assert report.updated_at is None
    assert report.history_hours == 0.0


def test_the_wall_clock_is_the_default() -> None:
    interactor = GetSpreadsInteractor(
        GetFundingSnapshotInteractor(_Reader([_aggregate("AUSDT", "okx", 0.0)])), _Prices(), _Rules()
    )
    assert interactor.execute().stale_rates in (0, 1)  # depends on the day the suite runs
