"""The rate repository's partition bounds - window vs retention."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository


def _repo(**kw) -> ParquetRateRepository:
    return ParquetRateRepository(funding_path="/nonexistent", interval_provider=MagicMock(), **kw)


class TestPartitionBounds:
    def test_absolute_window_bounds_both_ends(self) -> None:
        repo = _repo(window=(datetime(2026, 7, 4, tzinfo=UTC), datetime(2026, 7, 25, tzinfo=UTC)))
        assert repo._partition_bounds() == ("2026-07-04", "2026-07-25")

    def test_retention_bounds_only_the_past(self) -> None:
        lo, hi = _repo(retention_days=21)._partition_bounds()
        assert lo is not None and hi is None

    def test_unbounded_by_default(self) -> None:
        assert _repo()._partition_bounds() == (None, None)
