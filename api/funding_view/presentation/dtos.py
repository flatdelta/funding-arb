"""Response DTOs for funding-view endpoints."""

from __future__ import annotations

from datetime import datetime

from api.api_platform.presentation.dtos import ApiResponseBase
from api.funding_view.domain.coverage import VenueCoverage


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


class VenueRateItem(ApiResponseBase):
    exchange: str
    is_dex: bool
    rate_8h: float
    avg_rate_8h: float
    interval_hours: int
    price: float | None
    taker_fee: float | None
    timestamp: datetime
    # False when the price is too far from the pair's to be the same contract.
    same_price: bool


class SpreadItem(ApiResponseBase):
    """The widest pair of one symbol. Rates and fees are fractions."""

    symbol: str
    long_exchange: str
    short_exchange: str
    spread_8h: float
    avg_spread_8h: float
    price_gap: float | None
    round_trip_fee: float | None
    hours_to_cover_fees: float | None
    # Every venue that lists the symbol, lowest rate first.
    venues: list[VenueRateItem]


class SpreadsResponse(ApiResponseBase):
    items: list[SpreadItem]
    total: int
    exchanges: list[str]
    updated_at: datetime | None
    history_hours: float
    required_history_hours: float | None
    stale_rates: int
    price_mismatches: int


class VenueCoverageItem(ApiResponseBase):
    """What the daemon has collected from one venue in the last 72 hours."""

    exchange: str
    is_dex: bool
    # Markets with a current rate.
    markets: int
    # Of those, the ones that also have a current price.
    priced: int
    # Markets seen in the window whose rate stopped updating.
    stopped: int
    last_sample: datetime
    # Age of the oldest rate, so 72 at most.
    history_hours: float

    @classmethod
    def from_view(cls, v: VenueCoverage) -> VenueCoverageItem:
        return cls(
            exchange=v.exchange,
            is_dex=v.is_dex,
            markets=v.markets,
            priced=v.priced,
            stopped=v.stopped,
            last_sample=v.last_sample,
            history_hours=v.history_hours,
        )


class VenueCoverageResponse(ApiResponseBase):
    items: list[VenueCoverageItem]
