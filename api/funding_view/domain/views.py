"""Read-DTOs for funding-view (domain layer - no infra deps)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class FundingSnapshotView:
    """Latest (symbol, exchange) snapshot enriched with derived metrics."""

    timestamp: datetime
    symbol: str
    exchange: str
    rate: float
    rate_8h: float
    interval_hours: int
    predicted_rate: float | None
    avg_3d_apr: float | None
    samples_3d: int
    avg_rate_8h: float
    first_timestamp: datetime


@dataclass(frozen=True, slots=True)
class FundingAggregate:
    """Per-(symbol, exchange) reduction of records in a time window."""

    timestamp: datetime
    symbol: str
    exchange: str
    rate_latest: float
    rate_8h_latest: float
    interval_hours_latest: int
    predicted_rate_latest: float | None
    avg_rate_8h: float
    samples: int
    first_timestamp: datetime
