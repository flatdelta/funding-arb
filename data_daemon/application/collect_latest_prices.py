"""Command: refresh the 60s latest-prices snapshot."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Protocol

import structlog

from data_daemon.domain.models import PriceRecord
from data_daemon.domain.ports import PriceSource
from shared.json_contracts import LatestPriceEntry, LatestPricesSnapshot


log = structlog.get_logger()


class LatestPricesWriterPort(Protocol):
    """Structural port: writes one snapshot, atomically."""

    def write(self, snapshot: LatestPricesSnapshot) -> None: ...


class CollectLatestPricesHandler:
    def __init__(self, sources: list[PriceSource], writer: LatestPricesWriterPort) -> None:
        self._sources = sources
        self._writer = writer

    async def execute(self) -> int:
        now = datetime.now(UTC)
        tasks = [self._fetch(src, now) for src in self._sources]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        entries: list[LatestPriceEntry] = []
        for src, result in zip(self._sources, results, strict=True):
            if isinstance(result, BaseException):
                log.warning(
                    "latest_prices_fetch_failed",
                    exchange=src.exchange_name,
                    error=str(result)[:200],
                )
                continue
            entries.extend(
                LatestPriceEntry(
                    symbol=rec.symbol,
                    exchange=rec.exchange,
                    price=rec.price,
                    price_time=(rec.price_time.isoformat() if rec.price_time is not None else None),
                )
                for rec in result
            )

        self._writer.write(LatestPricesSnapshot(ts=now.isoformat(), prices=entries))
        return len(entries)

    @staticmethod
    async def _fetch(src: PriceSource, now: datetime) -> list[PriceRecord]:
        light = getattr(src, "fetch_latest_prices", None)
        if light is not None:
            return await light(now)  # type: ignore[no-any-return]
        return await src.fetch_prices(now)
