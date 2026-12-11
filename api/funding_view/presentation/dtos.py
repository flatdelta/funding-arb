"""Response DTOs for funding-view endpoints."""

from __future__ import annotations

from datetime import datetime

from api.api_platform.presentation.dtos import ApiResponseBase


class FundingSnapshotItem(ApiResponseBase):
    timestamp: datetime
    symbol: str
    exchange: str
    rate: float
    rate_8h: float
    interval_hours: int
    predicted_rate: float | None
    avg_3d_apr: float | None
    samples_3d: int


class FundingSnapshotResponse(ApiResponseBase):
    items: list[FundingSnapshotItem]
    total: int
