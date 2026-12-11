"""Reader ports for funding_view (hard review #9)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from api.funding_view.domain.views import FundingAggregate, FundingSnapshotView


class FundingReaderPort(Protocol):
    def read_aggregates_since(self, since: datetime) -> list[FundingAggregate]: ...


class SnapshotCachePort(Protocol):
    def get(
        self,
        *,
        symbols: Iterable[str] | None,
        exchanges: Iterable[str] | None,
        avg_window_hours: int,
    ) -> tuple[object | None, list[FundingSnapshotView] | None]: ...
    def put(self, key: object, value: list[FundingSnapshotView]) -> None: ...
    def current_id(
        self,
        *,
        symbols: Iterable[str] | None,
        exchanges: Iterable[str] | None,
        avg_window_hours: int,
    ) -> str | None: ...
