from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import polars as pl
import structlog

from bot.domain.value_objects.symbol import Symbol
from shared.market_data_schema import PRICES_HOURLY_PYARROW_SCHEMA, partition_files_since, scan_dataset


log = structlog.get_logger()

_MIN_OBSERVATIONS = 10
_HOURS_PER_YEAR = 8760


@dataclass(frozen=True, slots=True)
class VolatilityThresholds:
    """Configurable thresholds (mirrors CSV impl)."""

    max_annualized_vol: float = 5.0
    window_hours: int = 168


class ParquetVolatilityChecker:
    """Implements bot.application.ports.VolatilityChecker over parquet."""

    def __init__(
        self,
        prices_path: str | Path,
        thresholds: VolatilityThresholds,
        *,
        blocking: bool = False,
    ) -> None:
        self._root = Path(prices_path)
        self._thresholds = thresholds
        self._blocking = blocking
        # symbol -> annualized vol (computed on refresh)
        self._cache: dict[str, float] = {}
        self._seen_files: frozenset[Path] = frozenset()
        # In-flight background refresh; also the strong ref that keeps the task
        # alive (create_task results are weakly held by the loop).
        self._refresh_task: asyncio.Task[None] | None = None

    # Port method

    async def check(self, *, symbol: Symbol) -> bool:
        await self._auto_refresh()
        vol = self._cache.get(symbol.value)
        if vol is None:
            log.debug("volatility_no_data", symbol=symbol.value)
            return True

        passed = vol <= self._thresholds.max_annualized_vol
        log.info(
            "volatility_check",
            symbol=symbol.value,
            annualized_vol=f"{vol:.2f}",
            threshold=f"{self._thresholds.max_annualized_vol:.2f}",
            passed=passed,
            blocking=self._blocking,
        )
        return not (not passed and self._blocking)

    # Refresh

    async def _auto_refresh(self) -> None:
        if not self._root.exists():  # pragma: no cover - dataset-missing guard
            return
        cutoff = datetime.now(UTC) - timedelta(hours=self._thresholds.window_hours)
        relevant = partition_files_since(self._root, cutoff)
        if relevant == self._seen_files:  # pragma: no cover - cache-hit shortcut
            return
        # Full-window recompute: reads every partition in the window, sorts and
        # groups by symbol, then annualises per-symbol vol - a ~100s polars
        # collect on the memory-constrained dry_run cgroup. Run it OFF the event
        # loop so it can't stall the bot heartbeat (30s cadence vs 90s stale
        # threshold) or freeze async position-management for its duration.
        if not self._cache:
            # Cold start: no window to serve yet - block this one check so the
            # very first scan gates on real vols, not "no data" passes.
            await asyncio.to_thread(self._refresh, relevant, cutoff)
            return
        # Warm cache: kick the recompute into the background and keep serving
        # the previous window (<=1 hourly partition stale).
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(
                asyncio.to_thread(self._refresh, relevant, cutoff),
                name="volatility_cache_refresh",
            )
            self._refresh_task.add_done_callback(self._on_refresh_done)

    def _on_refresh_done(self, task: asyncio.Task[None]) -> None:
        # Consume the outcome so a failed refresh never becomes an "exception
        # was never retrieved" warning. _seen_files is only advanced on
        # success, so the next check() retries naturally.
        if task.cancelled():  # pragma: no cover - shutdown path
            return
        exc = task.exception()
        if exc is not None:
            log.warning("volatility_refresh_failed", error=repr(exc)[:200])

    async def wait_for_refresh(self) -> None:
        """Await the in-flight background refresh, if any (test hook)."""
        if self._refresh_task is not None:
            await self._refresh_task

    def _refresh(self, files: frozenset[Path], cutoff: datetime) -> None:
        # Build into a local dict and swap at the end: with the background
        # refresh, checks read the cache *while* this runs - they must see the
        # complete previous window, never a half-built one.
        if not files:  # pragma: no cover - empty-file-set early return
            self._cache = {}
            self._seen_files = files
            return

        df = scan_dataset(files, PRICES_HOURLY_PYARROW_SCHEMA).collect().filter(pl.col("timestamp") >= cutoff)
        if df.is_empty():  # pragma: no cover - all-rows-out-of-window guard
            self._cache = {}
            self._seen_files = files
            return

        # Group by symbol; for each, compute std of log-returns over the
        # chronologically-sorted price series. Polars groupby + apply runs on
        # Rust side; the python loop only iterates symbols (not rows).
        df = df.sort("timestamp")
        cache: dict[str, float] = {}
        for sym, group in df.group_by("symbol", maintain_order=True):
            symbol_str = sym[0] if isinstance(sym, tuple) else sym
            prices = group["price"].to_list()
            if len(prices) < _MIN_OBSERVATIONS:  # pragma: no cover - per-symbol min-observations guard
                continue
            vol = _annualized_vol(prices)
            if vol is not None:  # pragma: no cover - branch covered indirectly; defensive vol-None guard
                cache[symbol_str] = vol

        self._cache = cache
        self._seen_files = files
        log.debug(
            "parquet_volatility_cache_refreshed",
            symbols=len(cache),
            files=len(files),
            window_hours=self._thresholds.window_hours,
        )


def _annualized_vol(prices: list[float]) -> float | None:
    n = len(prices)
    if n < 2:
        return None
    returns: list[float] = []
    for i in range(1, n):
        if prices[i - 1] <= 0 or prices[i] <= 0:
            continue
        returns.append(math.log(prices[i] / prices[i - 1]))
    if len(returns) < _MIN_OBSERVATIONS - 1:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    std = math.sqrt(variance)
    return std * math.sqrt(_HOURS_PER_YEAR)
