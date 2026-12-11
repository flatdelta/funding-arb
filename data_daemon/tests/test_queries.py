"""Smoke coverage for GetStatsQuery - a pass-through over MarketDataWriter."""

from __future__ import annotations

from typing import cast

from data_daemon.application.queries import GetStatsQuery
from data_daemon.domain.ports import MarketDataWriter


class _FakeWriter:
    def stats(self) -> dict[str, dict[str, float]]:
        return {"funding": {"writes": 42.0, "errors": 0.0}}


def test_get_stats_query_returns_writer_stats() -> None:
    query = GetStatsQuery(cast("MarketDataWriter", _FakeWriter()))
    assert query.execute() == {"funding": {"writes": 42.0, "errors": 0.0}}
