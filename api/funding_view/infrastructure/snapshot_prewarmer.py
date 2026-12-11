"""Periodic background task that re-runs the snapshot interactor so the in-process LRU stays warm."""

from __future__ import annotations

import asyncio
from contextlib import suppress

import structlog

from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)


log = structlog.get_logger()


_DEFAULT_INTERVAL_S = 30.0


class SnapshotPrewarmer:
    def __init__(
        self,
        interactor: GetFundingSnapshotInteractor,
        interval_s: float = _DEFAULT_INTERVAL_S,
    ) -> None:
        if interval_s <= 0:
            raise ValueError(f"interval_s must be positive, got {interval_s}")
        self._interactor = interactor
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Prime the cache, then schedule the periodic refresh."""
        if self._task is not None:
            return
        await self._refresh_once()
        self._task = asyncio.create_task(self._loop(), name="snapshot-prewarm")

    async def stop(self) -> None:
        """Cancel and await the background task. Idempotent."""
        if self._task is None:
            return
        task = self._task
        self._task = None
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval_s)
            await self._refresh_once()

    async def _refresh_once(self) -> None:
        try:
            await asyncio.to_thread(self._interactor.execute)
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancel passthrough
            raise
        except Exception:
            # A single failed refresh shouldn't kill the loop - the next tick
            # will retry. Surface it for ops via structured log.
            log.exception("snapshot_prewarm_failed")
