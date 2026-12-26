"""A stop request ends every wait at once."""

from __future__ import annotations

import asyncio
import time

import pytest

from bot.application.services.stop_signal import StopSignal


@pytest.mark.asyncio
async def test_a_stop_ends_the_sleep() -> None:
    stop = StopSignal()
    asyncio.get_running_loop().call_later(0.01, stop.request)

    started = time.monotonic()
    await stop.sleep(60)

    assert time.monotonic() - started < 5
    assert stop.requested


@pytest.mark.asyncio
async def test_a_sleep_without_a_stop_runs_out() -> None:
    stop = StopSignal()

    await stop.sleep(0.01)

    assert not stop.requested


@pytest.mark.asyncio
async def test_work_that_finishes_returns_its_result_and_its_error() -> None:
    stop = StopSignal()

    async def answer() -> int:
        return 7

    async def broken() -> None:
        raise ValueError("no answer")

    assert await stop.unless_requested(answer()) == 7
    with pytest.raises(ValueError, match="no answer"):
        await stop.unless_requested(broken())


@pytest.mark.asyncio
async def test_a_stop_cancels_the_work_and_lets_it_unwind() -> None:
    stop = StopSignal()
    unwound = []

    async def long_read() -> str:
        try:
            await asyncio.sleep(60)
        finally:
            unwound.append(True)
        return "never"  # pragma: no cover

    asyncio.get_running_loop().call_later(0.01, stop.request)

    assert await stop.unless_requested(long_read()) is None
    assert unwound == [True]


@pytest.mark.asyncio
async def test_after_a_stop_nothing_starts() -> None:
    stop = StopSignal()
    stop.request()
    started = []

    async def work() -> None:
        started.append(True)  # pragma: no cover

    assert await stop.unless_requested(work()) is None
    assert started == []
