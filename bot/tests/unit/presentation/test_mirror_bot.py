"""MirrorBot runtime: listen, survive, sweep, stop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

from bot.infrastructure.shadow.live_feed import FeedEvent
from bot.presentation.mirror_bot import MirrorBot


_NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)


def _event(pid: str) -> FeedEvent:
    return FeedEvent(position_id=pid, event="opened", at=_NOW, received_at=_NOW)


class _ScriptedFeed:
    """Quacks like PsycopgLiveFeed: each connect() arms the next script entry; a script entry is a list
    of events to yield, or an exception to raise mid-stream.
    """

    def __init__(self, script: list[list[FeedEvent] | Exception]) -> None:
        self.script = list(script)
        self.connects = 0
        self.closed = 0

    async def connect(self) -> None:
        self.connects += 1

    async def close(self) -> None:
        self.closed += 1

    async def events(self) -> AsyncIterator[FeedEvent]:
        if not self.script:
            await asyncio.sleep(3600)  # quiet stream: park forever
        entry = self.script.pop(0)
        if isinstance(entry, Exception):
            raise entry
        for ev in entry:
            yield ev
        await asyncio.sleep(3600)


class _RecordingLifecycle:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.reconciles = 0
        self.reconcile_error: Exception | None = None

    async def handle_event(self, event) -> None:
        self.events.append(event.position_id)

    async def reconcile(self) -> None:
        self.reconciles += 1
        if self.reconcile_error is not None:
            err, self.reconcile_error = self.reconcile_error, None
            raise err


class _Sim:
    def __init__(self) -> None:
        self.ticks = 0

    async def tick(self) -> None:
        self.ticks += 1


class _Accrue:
    def __init__(self, *, fail_once: bool = False, count: int = 1) -> None:
        self.calls = 0
        self.fail_once = fail_once
        self.count = count

    async def execute(self):
        self.calls += 1
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("parquet hiccup")
        from bot.application.use_cases.accrue_funding import AccrueFundingResult
        from bot.domain.value_objects.money import Money

        return AccrueFundingResult(accrued_count=self.count, total_amount=Money(Decimal("0.5")), skipped=0)


async def _run_briefly(bot: MirrorBot, seconds: float) -> None:
    task = asyncio.create_task(bot.run())
    await asyncio.sleep(seconds)
    bot.stop()
    await asyncio.wait_for(task, timeout=2.0)


async def test_events_flow_into_the_lifecycle_and_stop_tears_down() -> None:
    feed = _ScriptedFeed([[_event("p1"), _event("p2")]])
    lifecycle = _RecordingLifecycle()
    bot = MirrorBot(
        feed=feed, lifecycle=lifecycle, accrue=_Accrue(), funding_simulator=_Sim(), accrual_interval_sec=0.02
    )

    await _run_briefly(bot, 0.1)

    assert lifecycle.events == ["p1", "p2"]
    assert lifecycle.reconciles >= 1  # the startup sweep
    assert feed.closed == 1


async def test_broken_stream_reconnects_and_reconciles() -> None:
    feed = _ScriptedFeed([RuntimeError("live pg restarted"), [_event("after")]])
    lifecycle = _RecordingLifecycle()
    bot = MirrorBot(
        feed=feed,
        lifecycle=lifecycle,
        accrue=_Accrue(),
        funding_simulator=_Sim(),
        accrual_interval_sec=1.0,
        reconnect_backoff_sec=0.01,
    )

    await _run_briefly(bot, 0.2)

    assert feed.connects >= 2  # initial + reconnect
    assert lifecycle.reconciles >= 2  # startup + post-reconnect (the spec's pin)
    assert lifecycle.events == ["after"]


async def test_reconnect_failure_retries_next_lap() -> None:
    class _StubbornFeed(_ScriptedFeed):
        async def connect(self) -> None:
            self.connects += 1
            if self.connects == 2:  # the first reconnect attempt fails too
                raise RuntimeError("still down")

    feed = _StubbornFeed([RuntimeError("boom"), RuntimeError("boom again"), [_event("finally")]])
    lifecycle = _RecordingLifecycle()
    bot = MirrorBot(
        feed=feed,
        lifecycle=lifecycle,
        accrue=_Accrue(),
        funding_simulator=_Sim(),
        accrual_interval_sec=1.0,
        reconnect_backoff_sec=0.01,
    )

    await _run_briefly(bot, 0.3)

    assert feed.connects >= 3
    assert lifecycle.events == ["finally"]


async def test_accrual_runs_periodically_and_a_failure_does_not_kill_the_loop() -> None:
    feed = _ScriptedFeed([])
    lifecycle = _RecordingLifecycle()
    accrue = _Accrue(fail_once=True)
    bot = MirrorBot(feed=feed, lifecycle=lifecycle, accrue=accrue, funding_simulator=_Sim(), accrual_interval_sec=0.02)

    await _run_briefly(bot, 0.15)

    assert accrue.calls >= 2  # failed once, kept going


async def test_zero_accruals_stay_quiet_and_periodic_reconcile_fires_and_survives_errors() -> None:
    feed = _ScriptedFeed([])
    lifecycle = _RecordingLifecycle()
    bot = MirrorBot(
        feed=feed,
        lifecycle=lifecycle,
        accrue=_Accrue(count=0),
        funding_simulator=_Sim(),
        accrual_interval_sec=0.02,
        reconcile_interval_sec=0.04,
    )

    task = asyncio.create_task(bot.run())
    await asyncio.sleep(0.01)  # startup reconcile done (fail-fast by design)
    lifecycle.reconcile_error = RuntimeError("sweep glitch")  # eaten by a PERIODIC sweep
    await asyncio.sleep(0.25)
    bot.stop()
    await asyncio.wait_for(task, timeout=2.0)

    assert lifecycle.reconciles >= 3  # startup + failed periodic + surviving periodic


async def test_docker_heartbeat_file_is_refreshed(tmp_path, monkeypatch) -> None:
    """The compose healthcheck reads logs/.heartbeat - the mirror must feed it exactly like TradingBot,
    or the container reads unhealthy.
    """
    hb = tmp_path / ".heartbeat"
    monkeypatch.setattr(MirrorBot, "_HEARTBEAT_PATH", hb)
    bot = MirrorBot(
        feed=_ScriptedFeed([]),
        lifecycle=_RecordingLifecycle(),
        accrue=_Accrue(count=0),
        funding_simulator=_Sim(),
        accrual_interval_sec=0.02,
    )

    await _run_briefly(bot, 0.1)

    assert hb.exists() and float(hb.read_text()) > 0


async def test_funding_simulator_ticks_before_every_accrual() -> None:
    feed = _ScriptedFeed([])
    sim = _Sim()
    accrue = _Accrue(count=0)
    bot = MirrorBot(
        feed=feed,
        lifecycle=_RecordingLifecycle(),
        accrue=accrue,
        funding_simulator=sim,
        accrual_interval_sec=0.02,
    )

    await _run_briefly(bot, 0.12)

    assert sim.ticks >= 2
    assert sim.ticks >= accrue.calls  # never accrue without a settle first
