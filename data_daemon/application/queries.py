"""Queries (CQS read-side): stats, coverage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from data_daemon.domain.ports import FundingRateReader, MarketDataWriter


class GetStatsQuery:
    """Returns collection statistics from the data writer."""

    def __init__(self, writer: MarketDataWriter) -> None:
        self._writer = writer

    def execute(self) -> dict[str, dict[str, float]]:
        return self._writer.stats()


@dataclass(frozen=True, slots=True)
class Coverage:
    """Perpetual markets with a funding sample, per venue and across venues."""

    markets_by_venue: dict[str, int]
    symbols: int
    cross_venue_symbols: int

    def render(self) -> str:
        width = max(len(venue) for venue in self.markets_by_venue)
        lines = [f"{venue:<{width}}  {markets:>5}" for venue, markets in self.markets_by_venue.items()]
        lines.append(
            f"{len(self.markets_by_venue)} venues, {sum(self.markets_by_venue.values())} markets, "
            f"{self.symbols} symbols, {self.cross_venue_symbols} of them on two or more venues"
        )
        return "\n".join(lines)


class GetCoverageQuery:
    """What the daemon has collected since a moment: the first thing to look at after a start."""

    def __init__(self, reader: FundingRateReader) -> None:
        self._reader = reader

    def execute(self, since: datetime) -> Coverage:
        venues_by_symbol: dict[str, set[str]] = {}
        for sample in self._reader.read_recent_samples(None, since):
            venues_by_symbol.setdefault(sample.symbol, set()).add(sample.exchange)
        markets: dict[str, int] = {}
        for venues in venues_by_symbol.values():
            for venue in venues:
                markets[venue] = markets.get(venue, 0) + 1
        return Coverage(
            markets_by_venue=dict(sorted(markets.items())),
            symbols=len(venues_by_symbol),
            cross_venue_symbols=sum(1 for venues in venues_by_symbol.values() if len(venues) > 1),
        )
