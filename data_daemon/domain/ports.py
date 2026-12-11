"""Ports (interfaces) that the application layer depends on."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from .entities.watchlist import Watchlist
from .models import FundingRateRecord, FundingRateSample, Heartbeat, LiquidityRecord, PriceRecord


# Exchange data sources


class FundingSource(ABC):
    """Fetches current funding rates from a single exchange."""

    @property
    @abstractmethod
    def exchange_name(self) -> str: ...

    @abstractmethod
    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        """Return normalised (rate_8h) records."""


class PriceSource(ABC):
    """Fetches current prices from a single exchange."""

    @property
    @abstractmethod
    def exchange_name(self) -> str: ...

    @abstractmethod
    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]: ...


class LiquiditySource(ABC):
    """Fetches OI / bid-ask / depth from a single exchange."""

    @property
    @abstractmethod
    def exchange_name(self) -> str: ...

    @abstractmethod
    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]: ...

    @abstractmethod
    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Fetch real orderbook for a single symbol (watchlist enrichment)."""


# Persistence


class FundingRateReader(ABC):
    """Reads recent funding samples back from the market-data store."""

    @abstractmethod
    def read_recent_samples(self, symbols: set[str] | None, since: datetime) -> list[FundingRateSample]:
        """Funding samples observed at/after ``since``."""


class MarketDataWriter(ABC):
    """Appends market-data records to persistent storage."""

    @abstractmethod
    def initialize(self) -> None:
        """Prepare storage (create tables / files / indexes)."""

    @abstractmethod
    def append_funding_rates(self, records: list[FundingRateRecord]) -> int: ...

    @abstractmethod
    def append_prices(self, records: list[PriceRecord]) -> int: ...

    @abstractmethod
    def append_liquidity(self, records: list[LiquidityRecord]) -> int: ...

    @abstractmethod
    def stats(self) -> dict[str, dict[str, float]]:
        """Return collection statistics per data type."""


class WatchlistStore(ABC):
    """Persists the enrichment watchlist across restarts."""

    @abstractmethod
    def load(self, ttl_hours: int) -> Watchlist:
        """Load and return a Watchlist entity (expired entries filtered)."""

    @abstractmethod
    def save(self, watchlist: Watchlist) -> None: ...


class HeartbeatWriter(ABC):
    """Writes a heartbeat file for the external healthcheck."""

    @abstractmethod
    def write(self, heartbeat: Heartbeat) -> None: ...


# Exchange lifecycle


class ExchangeConnection(ABC):
    """Async lifecycle for exchange connections (CCXT / HTTP)."""

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...
