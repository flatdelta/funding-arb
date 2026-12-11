"""Queries (CQS read-side): stats, health status."""

from __future__ import annotations

from data_daemon.domain.ports import MarketDataWriter


class GetStatsQuery:
    """Returns collection statistics from the data writer."""

    def __init__(self, writer: MarketDataWriter) -> None:
        self._writer = writer

    def execute(self) -> dict[str, dict[str, float]]:
        return self._writer.stats()
