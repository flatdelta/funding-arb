"""Reader ports for funding_view (hard review #9)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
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


@dataclass(frozen=True, slots=True)
class EngineRules:
    """What the spreads view quotes from the engine's config."""

    taker_fees: Mapping[str, float] = field(default_factory=dict)
    min_rate_history_hours: float | None = None


class EngineRulesPort(Protocol):
    def current(self) -> EngineRules: ...


class MarkPricesPort(Protocol):
    def latest(self) -> Mapping[tuple[str, str], float]:
        """Current price by ``(exchange, symbol)``; a missing key is unknown."""
        ...
