"""A restart with open positions knows their funding on the first tick."""

from __future__ import annotations

import asyncio

import pytest
import structlog

from bot.application.services import tick_orchestrator as module
from bot.application.services.tick_orchestrator import TickPhase
from bot.tests.unit.application.services.test_max_per_exchange import (
    SYM_A,
    _build_orchestrator,
    _make_open_position,
)


class _ColdSimulator:
    """Slow the first time it completes, instant after that."""

    def __init__(self, cold_sec: float) -> None:
        self._cold_sec = cold_sec
        self.runs = 0

    async def tick(self) -> None:
        if not self.runs:
            await asyncio.sleep(self._cold_sec)
        self.runs += 1


async def _restored(monkeypatch, simulator):
    monkeypatch.setattr(module, "TIMEOUT_SIMULATE", 0.02)
    orchestrator, positions, *_ = _build_orchestrator()
    await positions.save(_make_open_position(symbol=SYM_A))
    orchestrator._funding_simulator = simulator
    return orchestrator


@pytest.mark.asyncio
async def test_the_first_tick_after_a_warm_up_keeps_its_budget(monkeypatch) -> None:
    simulator = _ColdSimulator(0.1)
    orchestrator = await _restored(monkeypatch, simulator)

    await orchestrator.warm_up()
    report = await orchestrator.execute(tick_num=1)

    assert simulator.runs == 2
    assert [e for e in report.errors if e.phase is TickPhase.SIMULATE] == []


@pytest.mark.asyncio
async def test_without_a_warm_up_the_first_tick_times_out(monkeypatch) -> None:
    orchestrator = await _restored(monkeypatch, _ColdSimulator(0.1))

    report = await orchestrator.execute(tick_num=1)

    assert [e.is_timeout for e in report.errors if e.phase is TickPhase.SIMULATE] == [True]


@pytest.mark.asyncio
async def test_a_warm_up_that_fails_does_not_stop_the_start(monkeypatch) -> None:
    class Broken:
        async def tick(self) -> None:
            raise RuntimeError("no tape")

    orchestrator = await _restored(monkeypatch, Broken())

    with structlog.testing.capture_logs() as logs:
        await orchestrator.warm_up()

    assert [(e["event"], e["log_level"]) for e in logs] == [("funding_warm_up_failed", "warning")]


@pytest.mark.asyncio
async def test_a_warm_up_that_hangs_gives_up(monkeypatch) -> None:
    monkeypatch.setattr(module, "TIMEOUT_WARM_UP", 0.01)
    orchestrator = await _restored(monkeypatch, _ColdSimulator(60))

    await asyncio.wait_for(orchestrator.warm_up(), timeout=5)
