"""Domain models for market data collection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from shared.json_contracts import HeartbeatSnapshot as Heartbeat


__all__ = [
    "FundingRateRecord",
    "Heartbeat",
    "LiquidityRecord",
    "PriceRecord",
    "ms_to_datetime",
]


def ms_to_datetime(ms: float | int | None) -> datetime | None:
    """Convert an exchange epoch-millisecond timestamp to tz-aware UTC."""
    if ms is None or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


@dataclass(frozen=True, slots=True)
class FundingRateRecord:
    """Single funding rate observation from one exchange."""

    timestamp: datetime
    symbol: str
    exchange: str
    rate: float
    rate_8h: float
    interval_hours: int
    predicted_rate: float | None = None


@dataclass(frozen=True, slots=True)
class PriceRecord:
    """Hourly price snapshot for one symbol on one exchange."""

    timestamp: datetime
    symbol: str
    exchange: str
    price: float
    # Exchange-reported time of the price (last-trade / ticker time), distinct
    # from `timestamp` (collection-cycle time). None when the venue doesn't
    # expose it.
    price_time: datetime | None = None


@dataclass(frozen=True, slots=True)
class LiquidityRecord:
    """Hourly liquidity snapshot (OI, spread, depth)."""

    timestamp: datetime
    symbol: str
    exchange: str
    oi_usd: float
    bid_ask_pct: float
    depth_usd: float = 0.0
    best_bid: float = 0.0
    best_ask: float = 0.0
    # How depth_usd was measured: "book" (venue's own top-N snapshot), "rest"
    # (generic ccxt order-book read), "" (not measured).
    depth_basis: Literal['', 'book', 'rest'] = ''


@dataclass(frozen=True, slots=True)
class FundingRateSample:
    """Minimal funding observation read back from the market-data store."""

    symbol: str
    exchange: str
    rate_8h: float
