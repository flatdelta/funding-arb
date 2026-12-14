"""The daemon's read-side queries: collection statistics and venue coverage."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from data_daemon.application.queries import GetCoverageQuery, GetStatsQuery
from data_daemon.domain.models import FundingRateSample
from data_daemon.domain.ports import MarketDataWriter


class _FakeWriter:
    def stats(self) -> dict[str, dict[str, float]]:
        return {"funding": {"writes": 42.0, "errors": 0.0}}


def test_get_stats_query_returns_writer_stats() -> None:
    query = GetStatsQuery(cast("MarketDataWriter", _FakeWriter()))
    assert query.execute() == {"funding": {"writes": 42.0, "errors": 0.0}}


class _Samples:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows
        self.asked: tuple[set[str] | None, datetime] | None = None

    def read_recent_samples(self, symbols: set[str] | None, since: datetime) -> list[FundingRateSample]:
        self.asked = (symbols, since)
        return [FundingRateSample(symbol=s, exchange=e, rate_8h=0.0) for s, e in self._rows]


class TestCoverage:
    _SINCE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    def test_counts_markets_per_venue_and_the_symbols_two_venues_share(self) -> None:
        reader = _Samples(
            [
                ("BTCUSDT", "binance"),
                ("BTCUSDT", "binance"),  # a second cycle, the same market
                ("BTCUSDT", "hyperliquid"),
                ("ETHUSDT", "binance"),
                ("DOGEUSDT", "okx"),
            ]
        )

        coverage = GetCoverageQuery(reader).execute(self._SINCE)  # type: ignore[arg-type]

        assert coverage.markets_by_venue == {"binance": 2, "hyperliquid": 1, "okx": 1}
        assert coverage.symbols == 3
        assert coverage.cross_venue_symbols == 1
        assert reader.asked == (None, self._SINCE)

    def test_nothing_collected_yet(self) -> None:
        coverage = GetCoverageQuery(_Samples([])).execute(self._SINCE)  # type: ignore[arg-type]

        assert coverage.markets_by_venue == {}
        assert coverage.cross_venue_symbols == 0

    def test_renders_one_line_per_venue_and_a_total(self) -> None:
        reader = _Samples([("BTCUSDT", "binance"), ("BTCUSDT", "hyperliquid"), ("ETHUSDT", "binance")])

        text = GetCoverageQuery(reader).execute(self._SINCE).render()  # type: ignore[arg-type]

        assert text.splitlines() == [
            "binance          2",
            "hyperliquid      1",
            "2 venues, 3 markets, 2 symbols, 1 of them on two or more venues",
        ]
