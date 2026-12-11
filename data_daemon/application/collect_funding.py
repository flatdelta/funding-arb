"""Command: collect funding rates from all configured exchanges."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import structlog

from data_daemon.application.error_counters import ErrorCounters, categorize_exception
from data_daemon.domain.ports import FundingSource, MarketDataWriter


log = structlog.get_logger()


class CollectFundingRatesHandler:
    def __init__(
        self,
        sources: list[FundingSource],
        writer: MarketDataWriter,
        counters: ErrorCounters | None = None,
    ) -> None:
        self._sources = sources
        self._writer = writer
        self._counters = counters

    async def execute(self) -> int:
        """Collect from all sources concurrently; return total records written."""
        now = datetime.now(UTC)
        tasks = [src.fetch_funding_rates(now) for src in self._sources]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_records: list = []
        for src, result in zip(self._sources, results, strict=True):
            if isinstance(result, BaseException):  # pragma: no cover - per-source error path
                category = categorize_exception(result)
                log.error(
                    "funding_fetch_failed",
                    exchange=src.exchange_name,
                    error=str(result),
                    category=category.value,
                )
                if self._counters is not None:
                    self._counters.bump(src.exchange_name, category)
                continue
            all_records.extend(result)

        if all_records:
            written = self._writer.append_funding_rates(all_records)
            log.info("funding_collected", count=written)
            return written
        return 0
