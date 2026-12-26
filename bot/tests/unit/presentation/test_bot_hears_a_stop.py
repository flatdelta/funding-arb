"""`docker stop` reaches the bot while it waits, not after the kill."""

from __future__ import annotations

import asyncio
import os
import signal
import time

import pytest
from click.testing import CliRunner

import bot.__main__ as entry
from bot.application.services.stop_signal import StopSignal
from bot.application.services.tick_orchestrator import TickReport
from bot.presentation.bot import TradingBot
from bot.tests.unit.application._fakes.ports import FakeNotifier, FakePositionRepository
from bot.tests.unit.presentation.test_trading_bot_tick import _app_settings


class _Orchestrator:
    def __init__(self) -> None:
        self.stop = StopSignal()
        self.ticks = 0
        self.ticked = asyncio.Event()

    async def execute(self, tick_num: int) -> TickReport:
        self.ticks = tick_num
        self.ticked.set()
        return TickReport(tick=tick_num)


def _bot(tmp_path, monkeypatch, **wiring) -> tuple[TradingBot, _Orchestrator, FakeNotifier]:
    monkeypatch.setattr(TradingBot, "_HEARTBEAT_PATH", tmp_path / ".heartbeat")
    orchestrator, notifier = _Orchestrator(), FakeNotifier()
    bot = TradingBot(
        settings=_app_settings(scan_interval_sec=300),
        orchestrator=orchestrator,
        positions=FakePositionRepository(),
        notifier=notifier,
        **wiring,
    )
    return bot, orchestrator, notifier


@pytest.fixture(autouse=True)
def _restore_signal_handlers():
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in before.items():
        signal.signal(sig, handler)


@pytest.mark.asyncio
async def test_sigterm_during_the_sleep_ends_the_run_at_once(tmp_path, monkeypatch) -> None:
    bot, orchestrator, notifier = _bot(tmp_path, monkeypatch)
    run = asyncio.create_task(bot.run())
    await orchestrator.ticked.wait()
    await asyncio.sleep(0.01)  # into the 300 s sleep

    started = time.monotonic()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(run, timeout=5)

    assert time.monotonic() - started < 1
    assert orchestrator.ticks == 1
    assert [message for _, message in notifier.sent][-1] == "Bot stopped"


@pytest.mark.asyncio
async def test_a_stop_during_the_metadata_refresh_does_not_wait_for_it(tmp_path, monkeypatch) -> None:
    class SlowVenue:
        async def maybe_refresh(self) -> None:
            bot._shutdown()
            await asyncio.sleep(60)

    bot, *_ = _bot(tmp_path, monkeypatch, filter_refreshers=(SlowVenue(),))

    await asyncio.wait_for(bot.run(), timeout=5)


@pytest.mark.asyncio
async def test_the_pause_command_ends_the_run_too(tmp_path, monkeypatch) -> None:
    bot, orchestrator, _ = _bot(tmp_path, monkeypatch)
    run = asyncio.create_task(bot.run())
    await orchestrator.ticked.wait()

    await bot.handle_pause()

    await asyncio.wait_for(run, timeout=5)


def _run_the_command(monkeypatch, outcome):
    exits: list[int] = []

    async def finished(_config_path: str) -> None:
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(entry, "_run", finished)
    monkeypatch.setattr(entry.os, "_exit", exits.append)
    return CliRunner().invoke(entry.cli, ["run", "config.json"]), exits


def test_a_clean_stop_leaves_without_the_interpreter_teardown(monkeypatch) -> None:
    result, exits = _run_the_command(monkeypatch, None)

    assert exits == [0]
    assert result.exit_code == 0


def test_a_failure_keeps_its_own_exit_code(monkeypatch) -> None:
    result, exits = _run_the_command(monkeypatch, SystemExit("Startup reconciliation failed"))

    assert exits == []
    assert result.exit_code == 1
