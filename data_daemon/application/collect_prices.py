"""Command: collect prices from all configured exchanges."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import structlog

from data_daemon.application.error_counters import ErrorCounters, categorize_exception
from data_daemon.domain.ports import MarketDataWriter, PriceSource


log = structlog.get_logger()


class CollectPricesHandler:
    def __init__(
        self,
        sources: list[PriceSource],
        writer: MarketDataWriter,
        counters: ErrorCounters | None = None,
    ) -> None:
        self._sources = sources
        self._writer = writer
        self._counters = counters

    async def execute(self) -> int:
        now = datetime.now(UTC)
        tasks = [src.fetch_prices(now) for src in self._sources]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_records: list = []
        for src, result in zip(self._sources, results, strict=True):
            if isinstance(result, BaseException):  # pragma: no cover - per-source error path
                category = categorize_exception(result)
                log.error(
                    "price_fetch_failed",
                    exchange=src.exchange_name,
                    error=str(result),
                    category=category.value,
                )
                if self._counters is not None:
                    self._counters.bump(src.exchange_name, category)
                continue
            all_records.extend(result)

        if all_records:
            written = self._writer.append_prices(all_records)
            log.info("prices_collected", count=written)
            return written
        return 0  # pragma: no cover - no-records-collected fast path
