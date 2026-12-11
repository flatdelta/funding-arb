"""Retry decorator for exchange data sources."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, TypeVar

import structlog

from data_daemon.domain.models import (
    FundingRateRecord,
    LiquidityRecord,
    PriceRecord,
)
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    LiquiditySource,
    PriceSource,
)


log = structlog.get_logger()
T = TypeVar("T")


class RetryingSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    """Transparent retry wrapper around any exchange data source."""

    def __init__(
        self,
        inner: FundingSource | PriceSource | LiquiditySource | ExchangeConnection,
        max_retries: int = 3,
        base_delay: float = 2.0,
    ) -> None:
        self._inner: Any = inner
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._log = log.bind(
            exchange=inner.exchange_name,  # type: ignore[union-attr]
            decorator="retry",
        )

    @property
    def exchange_name(self) -> str:
        return self._inner.exchange_name  # type: ignore[no-any-return]

    def __getattr__(self, name: str) -> Any:
        """Everything this wrapper does not retry passes through untouched."""
        return getattr(self._inner, name)

    # lifecycle

    async def connect(self) -> None:
        await self._inner.connect()

    async def close(self) -> None:
        await self._inner.close()

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        return await self._with_retry(self._inner.fetch_funding_rates, timestamp)

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:  # pragma: no cover - retry pass-through
        return await self._with_retry(self._inner.fetch_prices, timestamp)

    # liquidity

    async def fetch_liquidity(
        self, timestamp: datetime
    ) -> list[LiquidityRecord]:  # pragma: no cover - retry pass-through
        return await self._with_retry(self._inner.fetch_liquidity, timestamp)

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        record: (
            LiquidityRecord | None
        ) = await self._inner.fetch_orderbook_depth(  # pragma: no cover - thin pass-through
            symbol, timestamp, depth_range_pct
        )
        return record  # pragma: no cover - thin pass-through

    # retry engine

    async def _with_retry(self, fn: Callable[..., Awaitable[T]], *args: Any) -> T:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                return await fn(*args)
            except Exception as exc:
                last_exc = exc
                if attempt < self._max_retries - 1:
                    delay = self._base_delay * (2**attempt)
                    self._log.warning(
                        "retry",
                        attempt=attempt + 1,
                        max=self._max_retries,
                        delay=delay,
                        error=str(exc),
                    )
                    await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]
