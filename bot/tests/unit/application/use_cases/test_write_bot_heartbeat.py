"""WriteBotHeartbeatUseCase - per-mode liveness self-report."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from bot.application.use_cases.write_bot_heartbeat import WriteBotHeartbeatUseCase
from shared.json_contracts import BotHeartbeatSnapshot


# Test doubles


@dataclass
class _CapturingWriter:
    last: BotHeartbeatSnapshot | None = None
    writes: int = 0

    async def write(self, snapshot: BotHeartbeatSnapshot) -> None:
        self.last = snapshot
        self.writes += 1


@dataclass
class _ExplodingWriter:
    async def write(self, snapshot: BotHeartbeatSnapshot) -> None:
        raise RuntimeError("disk full")


class _FakeHalt:
    def __init__(self, *, halted: bool = False, reason: str | None = None) -> None:
        self._halted = halted
        self._reason = reason

    async def is_halted(self) -> bool:
        return self._halted

    async def reason(self) -> str | None:
        return self._reason

    async def halt(self, *, reason: str) -> None:  # pragma: no cover - unused
        self._halted = True

    async def resume(self) -> None:  # pragma: no cover - unused
        self._halted = False


@dataclass
class _FakeClock:
    """Monotonically advances a fixed step per call."""

    now: datetime = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)
    step: timedelta = field(default=timedelta(seconds=30))

    def __call__(self) -> datetime:
        current = self.now
        self.now = self.now + self.step
        return current


def _uc(writer: object, halt: _FakeHalt, *, clock: _FakeClock | None = None, version: str | None = None):
    return WriteBotHeartbeatUseCase(
        writer=writer,  # type: ignore[arg-type]
        halt_switch=halt,
        version=version,
        now=clock or _FakeClock(),
    )


# Lifecycle


@pytest.mark.asyncio
async def test_starts_in_starting_state() -> None:
    w = _CapturingWriter()
    await _uc(w, _FakeHalt()).execute()
    assert w.last is not None
    assert w.last.state == "starting"


@pytest.mark.asyncio
async def test_mark_running_flips_to_running() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_running()
    await uc.execute()
    assert w.last is not None
    assert w.last.state == "running"


@pytest.mark.asyncio
async def test_running_bot_with_active_halt_reports_halted() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt(halted=True, reason="operator halt"))
    uc.mark_running()
    await uc.execute()
    assert w.last is not None
    assert w.last.state == "halted"
    assert w.last.detail == "operator halt"


@pytest.mark.asyncio
async def test_halt_ignored_when_not_running() -> None:
    # A halt file present during startup / after stop must not mask the
    # lifecycle phase - only a *running* bot can be halted.
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt(halted=True, reason="x"))
    uc.mark_stopped()
    await uc.execute()
    assert w.last is not None
    assert w.last.state == "stopped"


@pytest.mark.asyncio
async def test_mark_stopped_with_detail() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_stopped("shutdown_signal")
    await uc.execute()
    assert w.last is not None
    assert w.last.state == "stopped"
    assert w.last.detail == "shutdown_signal"


@pytest.mark.asyncio
async def test_mark_error_carries_detail() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_error("ValueError: boom")
    await uc.execute()
    assert w.last is not None
    assert w.last.state == "error"
    assert w.last.detail == "ValueError: boom"


@pytest.mark.asyncio
async def test_mark_running_clears_prior_detail() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_error("boom")
    uc.mark_running()
    await uc.execute()
    assert w.last is not None
    assert w.last.detail is None


# Telemetry


@pytest.mark.asyncio
async def test_loop_tick_increments_each_write() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    await uc.execute()
    first = w.last.loop_tick  # type: ignore[union-attr]
    await uc.execute()
    second = w.last.loop_tick  # type: ignore[union-attr]
    assert (first, second) == (1, 2)


@pytest.mark.asyncio
async def test_uptime_grows_from_construction() -> None:
    clock = _FakeClock(step=timedelta(seconds=30))
    w = _CapturingWriter()
    # constructor consumes now() once (t0); first execute() reads t0+30s.
    uc = _uc(w, _FakeHalt(), clock=clock)
    await uc.execute()
    assert w.last is not None
    assert w.last.uptime_seconds == 30


@pytest.mark.asyncio
async def test_version_passed_through() -> None:
    w = _CapturingWriter()
    await _uc(w, _FakeHalt(), version="9.9.9").execute()
    assert w.last is not None
    assert w.last.version == "9.9.9"


@pytest.mark.asyncio
async def test_phase_timeouts_zero_by_default() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_running()
    await uc.execute()
    assert w.last is not None
    assert w.last.phase_timeouts == 0
    assert w.last.last_phase_timeout_ts is None
    assert w.last.last_phase_timeout_phase is None


@pytest.mark.asyncio
async def test_record_phase_timeout_counts_and_stamps() -> None:
    clock = _FakeClock(step=timedelta(seconds=30))
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt(), clock=clock)
    uc.mark_running()
    uc.record_phase_timeout("scan")
    uc.record_phase_timeout("open")
    await uc.execute()
    assert w.last is not None
    assert w.last.phase_timeouts == 2
    # Last-write-wins: the most recent trip is the one surfaced.
    assert w.last.last_phase_timeout_phase == "open"
    assert w.last.last_phase_timeout_ts is not None
    parsed = datetime.fromisoformat(w.last.last_phase_timeout_ts)
    assert parsed.tzinfo is not None


@pytest.mark.asyncio
async def test_phase_timeouts_survive_across_writes() -> None:
    w = _CapturingWriter()
    uc = _uc(w, _FakeHalt())
    uc.mark_running()
    uc.record_phase_timeout("scan")
    await uc.execute()
    await uc.execute()  # no new trips - counter must not reset
    assert w.last is not None
    assert w.last.phase_timeouts == 1
    assert w.last.last_phase_timeout_phase == "scan"


@pytest.mark.asyncio
async def test_writer_error_is_swallowed() -> None:
    # A dashboard write hiccup must never propagate into the loop's alert path.
    uc = _uc(_ExplodingWriter(), _FakeHalt())
    uc.mark_running()
    await uc.execute()  # must not raise


@pytest.mark.asyncio
async def test_default_clock_uses_wall_time() -> None:
    # No `now` injected -> the real UTC clock drives ts/uptime.
    w = _CapturingWriter()
    uc = WriteBotHeartbeatUseCase(writer=w, halt_switch=_FakeHalt())
    uc.mark_running()
    await uc.execute()
    assert w.last is not None
    # ISO-8601 with a UTC offset, parseable by the reader.
    parsed = datetime.fromisoformat(w.last.ts)
    assert parsed.tzinfo is not None
    assert w.last.uptime_seconds is not None and w.last.uptime_seconds >= 0
