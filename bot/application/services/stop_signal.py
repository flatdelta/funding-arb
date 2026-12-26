"""A stop request that every wait in the trading loop hears at once."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine
from typing import Any


class StopSignal:
    # How long cancelled work may take to unwind.
    _UNWIND_SEC = 5.0

    def __init__(self) -> None:
        self._event = asyncio.Event()

    @property
    def requested(self) -> bool:
        return self._event.is_set()

    def request(self) -> None:
        self._event.set()

    async def sleep(self, seconds: float) -> None:
        """Sleep that a stop request ends."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout=seconds)

    async def unless_requested[T](self, work: Coroutine[Any, Any, T]) -> T | None:
        """The result of ``work``, or None if a stop came first."""
        if self.requested:
            work.close()
            return None
        task = asyncio.ensure_future(work)
        stop = asyncio.ensure_future(self._event.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
            return task.result() if task.done() else None
        finally:
            stop.cancel()
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=self._UNWIND_SEC)
