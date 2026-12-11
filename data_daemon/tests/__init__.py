"""Shared test fixtures: fake implementations of all domain ports."""

from __future__ import annotations

from datetime import UTC, datetime

from data_daemon.domain.entities.watchlist import Watchlist
from data_daemon.domain.models import (
    FundingRateRecord,
    Heartbeat,
    LiquidityRecord,
    PriceRecord,
)
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    HeartbeatWriter,
    LiquiditySource,
    MarketDataWriter,
    PriceSource,
    WatchlistStore,
)


_TS = datetime(2025, 1, 1, tzinfo=UTC)


class FakeFundingSource(FundingSource):
    def __init__(
        self,
        name: str,
        records: list[FundingRateRecord] | None = None,
    ) -> None:
        self._name = name
        self.records = records or []
        self.call_count = 0

    @property
    def exchange_name(self) -> str:
        return self._name

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        self.call_count += 1
        return self.records


class FakePriceSource(PriceSource):
    def __init__(
        self,
        name: str,
        records: list[PriceRecord] | None = None,
    ) -> None:
        self._name = name
        self.records = records or []

    @property
    def exchange_name(self) -> str:
        return self._name

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        return self.records


class FakeLiquiditySource(LiquiditySource):
    def __init__(
        self,
        name: str,
        records: list[LiquidityRecord] | None = None,
        orderbook: LiquidityRecord | None = None,
    ) -> None:
        self._name = name
        self.records = records or []
        self.orderbook = orderbook

    @property
    def exchange_name(self) -> str:
        return self._name

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        return self.records

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        return self.orderbook


class FailingSource(FundingSource, PriceSource, LiquiditySource):
    """Always raises to test error handling."""

    def __init__(self, name: str = "failing") -> None:
        self._name = name

    @property
    def exchange_name(self) -> str:
        return self._name

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        raise ConnectionError("API down")

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        raise ConnectionError("API down")

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        raise ConnectionError("API down")

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        raise ConnectionError("API down")


class FakeMarketDataWriter(MarketDataWriter):
    def __init__(self) -> None:
        self.funding: list[FundingRateRecord] = []
        self.prices: list[PriceRecord] = []
        self.liquidity: list[LiquidityRecord] = []

    def initialize(self) -> None:
        pass

    def append_funding_rates(self, records: list[FundingRateRecord]) -> int:
        self.funding.extend(records)
        return len(records)

    def append_prices(self, records: list[PriceRecord]) -> int:
        self.prices.extend(records)
        return len(records)

    def append_liquidity(self, records: list[LiquidityRecord]) -> int:
        self.liquidity.extend(records)
        return len(records)

    def stats(self) -> dict[str, dict[str, float]]:
        return {
            "funding_rates": {"records": len(self.funding), "size_mb": 0},
            "prices": {"records": len(self.prices), "size_mb": 0},
            "liquidity": {"records": len(self.liquidity), "size_mb": 0},
        }


class FakeWatchlistStore(WatchlistStore):
    def __init__(
        self,
        data: dict[str, dict[str, datetime]] | None = None,
    ) -> None:
        self._data: dict[str, dict[str, datetime]] = data or {}
        self.save_count = 0

    def load(self, ttl_hours: int) -> Watchlist:
        return Watchlist.from_raw(
            {s: dict(p) for s, p in self._data.items()},
            ttl_hours=ttl_hours,
        )

    def save(self, watchlist: Watchlist) -> None:
        self._data = watchlist.to_raw()
        self.save_count += 1


class FakeHeartbeatWriter(HeartbeatWriter):
    def __init__(self) -> None:
        self.last: Heartbeat | None = None
        self.write_count = 0

    def write(self, heartbeat: Heartbeat) -> None:
        self.last = heartbeat
        self.write_count += 1


class FakeConnection(ExchangeConnection):
    def __init__(self) -> None:
        self.connected = False
        self.closed = False

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True


# builders


def make_funding_record(
    symbol: str = "BTCUSDT",
    exchange: str = "binance",
    rate: float = 0.0001,
    rate_8h: float = 0.0001,
    interval: int = 8,
    ts: datetime = _TS,
) -> FundingRateRecord:
    return FundingRateRecord(
        timestamp=ts,
        symbol=symbol,
        exchange=exchange,
        rate=rate,
        rate_8h=rate_8h,
        interval_hours=interval,
    )


def make_price_record(
    symbol: str = "BTCUSDT",
    exchange: str = "binance",
    price: float = 50000.0,
    ts: datetime = _TS,
) -> PriceRecord:
    return PriceRecord(
        timestamp=ts,
        symbol=symbol,
        exchange=exchange,
        price=price,
    )


def make_liquidity_record(
    symbol: str = "BTCUSDT",
    exchange: str = "binance",
    ts: datetime = _TS,
) -> LiquidityRecord:
    return LiquidityRecord(
        timestamp=ts,
        symbol=symbol,
        exchange=exchange,
        oi_usd=1_000_000,
        bid_ask_pct=0.01,
        depth_usd=50_000,
        best_bid=49_999,
        best_ask=50_001,
    )
