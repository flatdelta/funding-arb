"""What a stop request does to a tick that is already running."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.application.services.tick_orchestrator import TickReport
from bot.domain.value_objects.symbol import Symbol
from bot.tests.unit.application.services.test_max_per_exchange import (
    ANCHOR,
    SYM_A,
    SYM_B,
    SYM_C,
    _build_orchestrator,
    _setup_symbol,
)


_PHASES = ("simulate", "accrue", "liquidation_check", "evaluate_and_close", "margin_check", "scan", "open")


def _traced(*, stop_in: str | None = None, hang: bool = False):
    """The real `execute` over phases that only note that they ran."""
    orchestrator, *_ = _build_orchestrator()
    ran: list[str] = []
    finished: list[str] = []

    def phase(name: str):
        async def run(*_args):
            ran.append(name)
            if name == stop_in:
                orchestrator.stop.request()
                await asyncio.sleep(60 if hang else 0.01)
            finished.append(name)
            return SimpleNamespace(ranked=("candidate",)) if name == "scan" else None

        return run

    for name in _PHASES:
        setattr(orchestrator, f"_phase_{name}", phase(name))
    return orchestrator, ran, finished


@pytest.mark.asyncio
async def test_without_a_stop_every_phase_runs() -> None:
    orchestrator, ran, _ = _traced()

    await orchestrator.execute(tick_num=1)

    assert tuple(ran) == _PHASES


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["accrue", "liquidation_check", "evaluate_and_close", "margin_check", "open"])
async def test_a_phase_that_writes_or_trades_finishes_and_is_the_last(name: str) -> None:
    orchestrator, ran, finished = _traced(stop_in=name)

    await orchestrator.execute(tick_num=1)

    assert ran == list(_PHASES[: _PHASES.index(name) + 1])
    assert finished == ran


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["simulate", "scan"])
async def test_a_phase_that_only_reads_is_cut_short(name: str) -> None:
    orchestrator, ran, finished = _traced(stop_in=name, hang=True)

    await asyncio.wait_for(orchestrator.execute(tick_num=1), timeout=5)

    assert ran == list(_PHASES[: _PHASES.index(name) + 1])
    assert name not in finished


@pytest.mark.asyncio
async def test_the_running_entry_completes_and_the_next_one_does_not_start() -> None:
    orchestrator, positions, rates, gateways = _build_orchestrator(max_per_exchange=3)
    for symbol in (SYM_A, SYM_B, SYM_C):
        _setup_symbol(symbol=symbol, rates=rates, gateways=gateways)
    execute = orchestrator._open.execute

    async def stop_during_the_first(request):
        orchestrator.stop.request()
        return await execute(request)

    orchestrator._open.execute = stop_during_the_first

    report = await orchestrator.execute(tick_num=1)

    assert len(report.opened) == 1
    assert len(await positions.list_open()) == 1


@pytest.mark.asyncio
async def test_the_running_exit_completes_and_the_next_one_does_not_start() -> None:
    orchestrator, *_ = _build_orchestrator()
    closed: list[Symbol] = []

    def due(symbol: Symbol):
        return SimpleNamespace(
            position=SimpleNamespace(id=symbol, symbol=symbol),
            decision=SimpleNamespace(should_exit=True, reason="max_hold", branch=None),
            long_reference_price=None,
            short_reference_price=None,
        )

    async def evaluate():
        return SimpleNamespace(evaluations=[due(SYM_A), due(SYM_B)])

    async def close(request):
        orchestrator.stop.request()
        await asyncio.sleep(0)
        closed.append(request.position_id)

    orchestrator._evaluate = SimpleNamespace(execute=evaluate)
    orchestrator._close = SimpleNamespace(execute=close)

    await orchestrator._phase_evaluate_and_close(TickReport(tick=1), ANCHOR)

    assert closed == [SYM_A]


@pytest.mark.asyncio
async def test_a_stop_does_not_wait_for_the_exit_evaluation() -> None:
    orchestrator, *_ = _build_orchestrator()
    report = TickReport(tick=1)

    async def evaluate():
        orchestrator.stop.request()
        await asyncio.sleep(60)

    orchestrator._evaluate = SimpleNamespace(execute=evaluate)

    await asyncio.wait_for(orchestrator._phase_evaluate_and_close(report, ANCHOR), timeout=5)

    assert report.closed == []
    assert report.errors == []
