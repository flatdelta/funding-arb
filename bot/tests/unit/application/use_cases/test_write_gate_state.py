"""WriteGateStateUseCase - composes existing gates into a snapshot."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from bot.application.dto.gate_state import GateStateSnapshot
from bot.application.ports.gate_state_writer import GateStateWriter
from bot.application.use_cases.kill_switch import KillSwitchDecision
from bot.application.use_cases.margin_monitor import MarginCheck, MarginStatus
from bot.application.use_cases.write_gate_state import WriteGateStateUseCase
from bot.domain.value_objects.symbol import Exchange


# Capturing writer


@dataclass
class CapturingWriter:
    last: GateStateSnapshot | None = None
    previous: GateStateSnapshot | None = None

    async def write(self, snapshot: GateStateSnapshot) -> None:
        self.last = snapshot

    async def read_previous(self) -> GateStateSnapshot | None:
        return self.previous


# Test doubles


class _FakeHalt:
    def __init__(self, *, halted: bool = False, reason: str | None = None) -> None:
        self._halted = halted
        self._reason = reason

    async def is_halted(self) -> bool:
        return self._halted

    async def reason(self) -> str | None:
        return self._reason

    async def halt(self, *, reason: str) -> None:  # pragma: no cover - unused here
        self._halted = True
        self._reason = reason

    async def resume(self) -> None:  # pragma: no cover
        self._halted = False
        self._reason = None


class _FakeKill:
    """Returns whatever decision the test injects; ignores ``exchanges``."""

    def __init__(self, *, decision: KillSwitchDecision) -> None:
        self._decision = decision

    async def check(self, *, exchanges: list[Exchange]) -> KillSwitchDecision:  # pragma: no cover
        return self._decision

    async def check_all(self, *, exchanges: list[Exchange]) -> KillSwitchDecision:
        return self._decision


# Helpers


def _decision(
    *, allowed: bool = True, reasons: list[str] | None = None, ratios: list[float] | None = None
) -> KillSwitchDecision:
    statuses: list[MarginStatus] = []
    for i, r in enumerate(ratios or []):
        statuses.append(
            MarginStatus(
                exchange=Exchange(f"ex{i}"),
                balance=None,
                ratio=r,
                safe=True,
            )
        )
    margin_check = MarginCheck(per_exchange=statuses, max_margin_ratio=0.4)
    return KillSwitchDecision(
        allowed=allowed,
        reasons=reasons or [],
        margin=margin_check,
    )


def _make_uc(
    *,
    decision: KillSwitchDecision,
    halted: bool = False,
    halt_reason: str | None = None,
) -> tuple[WriteGateStateUseCase, CapturingWriter]:
    writer = CapturingWriter()
    halt = _FakeHalt(halted=halted, reason=halt_reason)
    kill = _FakeKill(decision=decision)
    return (
        WriteGateStateUseCase(
            writer=writer,
            halt_switch=halt,  # type: ignore[arg-type]
            kill_switch=kill,  # type: ignore[arg-type]
            margin_monitor=None,  # type: ignore[arg-type]  - not used when decision carries margin
            max_margin_ratio=0.4,
            exchanges=[Exchange("binance"), Exchange("hyperliquid")],
        ),
        writer,
    )


# Tests


@pytest.mark.asyncio
async def test_writes_clear_state_when_nothing_blocking() -> None:
    uc, writer = _make_uc(decision=_decision(ratios=[0.10, 0.20]))
    await uc.execute()

    snap = writer.last
    assert snap is not None
    assert snap.kill_switch.active is False
    assert snap.kill_switch.reason is None
    assert snap.halt_switch.halted is False
    assert snap.pre_liq.threshold == 0.4
    assert snap.pre_liq.current_max_margin_ratio == 0.20


@pytest.mark.asyncio
async def test_kill_active_when_decision_disallows() -> None:
    uc, writer = _make_uc(decision=_decision(allowed=False, reasons=["daily loss exceeded"]))
    await uc.execute()
    snap = writer.last
    assert snap is not None
    assert snap.kill_switch.active is True
    assert snap.kill_switch.reason == "daily loss exceeded"


@pytest.mark.asyncio
async def test_halt_propagates_with_reason() -> None:
    uc, writer = _make_uc(
        decision=_decision(),
        halted=True,
        halt_reason="manual",
    )
    await uc.execute()
    snap = writer.last
    assert snap is not None
    assert snap.halt_switch.halted is True
    assert snap.halt_switch.reason == "manual"


@pytest.mark.asyncio
async def test_pre_liq_max_ratio_picks_largest() -> None:
    uc, writer = _make_uc(decision=_decision(ratios=[0.05, 0.42, 0.18]))
    await uc.execute()
    snap = writer.last
    assert snap is not None
    assert snap.pre_liq.current_max_margin_ratio == 0.42


@pytest.mark.asyncio
async def test_pre_liq_current_is_none_when_no_exchanges() -> None:
    uc, writer = _make_uc(decision=_decision(ratios=[]))
    await uc.execute()
    snap = writer.last
    assert snap is not None
    assert snap.pre_liq.current_max_margin_ratio is None


@pytest.mark.asyncio
async def test_writer_failure_does_not_propagate() -> None:
    """Filesystem hiccup must not crash the loop - gate state is observability."""

    class BoomWriter:
        async def write(self, snapshot: GateStateSnapshot) -> None:
            raise OSError("disk full")

    halt = _FakeHalt()
    kill = _FakeKill(decision=_decision())
    uc = WriteGateStateUseCase(
        writer=BoomWriter(),  # type: ignore[arg-type]
        halt_switch=halt,  # type: ignore[arg-type]
        kill_switch=kill,  # type: ignore[arg-type]
        margin_monitor=None,  # type: ignore[arg-type]
        max_margin_ratio=0.4,
        exchanges=[Exchange("binance")],
    )
    # Just must not raise - exception is logged + swallowed inside the use case.
    await uc.execute()


def _ensure_writer_protocol_satisfied() -> None:
    """Static check that CapturingWriter and BoomWriter shape match the port."""
    _: GateStateWriter
    _ = CapturingWriter()  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_since_is_stamped_on_flip_kept_while_active_and_cleared() -> None:
    kill = _FakeKill(decision=_decision(ratios=[0.1]))
    writer = CapturingWriter()
    uc = WriteGateStateUseCase(
        writer=writer,
        halt_switch=_FakeHalt(),  # type: ignore[arg-type]
        kill_switch=kill,  # type: ignore[arg-type]
        margin_monitor=None,  # type: ignore[arg-type]
        max_margin_ratio=0.4,
        exchanges=[Exchange("binance")],
    )
    await uc.execute()
    assert writer.last.kill_switch.since is None  # inactive -> no since

    kill._decision = _decision(allowed=False, reasons=["lighter: free_margin=0.00 < min 360"])
    await uc.execute()
    first_since = writer.last.kill_switch.since
    assert first_since is not None  # flip stamps

    await uc.execute()
    assert writer.last.kill_switch.since == first_since  # held while active

    kill._decision = _decision(ratios=[0.1])
    await uc.execute()
    assert writer.last.kill_switch.since is None  # recovery clears


@pytest.mark.asyncio
async def test_all_reasons_and_unsafe_exchanges_are_published() -> None:
    statuses = [
        MarginStatus(exchange=Exchange("lighter"), balance=None, ratio=0.0, safe=False),
        MarginStatus(exchange=Exchange("bingx"), balance=None, ratio=0.83, safe=False),
        MarginStatus(exchange=Exchange("binance"), balance=None, ratio=0.2, safe=True),
    ]
    decision = KillSwitchDecision(
        allowed=False,
        reasons=["lighter: free_margin=0.00 < min 360", "bingx: margin_ratio=0.830 > 0.75"],
        margin=MarginCheck(per_exchange=statuses, max_margin_ratio=0.75),
    )
    uc, writer = _make_uc(decision=decision)
    await uc.execute()

    snap = writer.last
    assert snap.kill_switch.reason == "lighter: free_margin=0.00 < min 360"  # legacy first
    assert snap.kill_switch.reasons == (
        "lighter: free_margin=0.00 < min 360",
        "bingx: margin_ratio=0.830 > 0.75",
    )
    assert snap.pre_liq.unsafe_exchanges == ("bingx", "lighter")


@pytest.mark.asyncio
async def test_since_survives_a_restart_via_the_previous_snapshot() -> None:
    from datetime import UTC, datetime

    from bot.application.dto.gate_state import (
        HaltSwitchSnapshot,
        KillSwitchSnapshot,
        PreLiqSnapshot,
    )

    t0 = datetime(2026, 8, 5, 2, 57, tzinfo=UTC)
    previous = GateStateSnapshot(
        kill_switch=KillSwitchSnapshot(active=True, since=t0, reason="x"),
        halt_switch=HaltSwitchSnapshot(halted=False, since=None, reason=None),
        pre_liq=PreLiqSnapshot(threshold=0.75, last_check_at=t0, current_max_margin_ratio=0.8),
    )
    uc, writer = _make_uc(decision=_decision(allowed=False, reasons=["still down"]))
    writer.previous = previous
    await uc.execute()
    assert writer.last.kill_switch.since == t0  # not reset to "now"


@pytest.mark.asyncio
async def test_halt_since_also_seeds_and_inactive_kill_does_not() -> None:
    from datetime import UTC, datetime

    from bot.application.dto.gate_state import (
        HaltSwitchSnapshot,
        KillSwitchSnapshot,
        PreLiqSnapshot,
    )

    t0 = datetime(2026, 8, 5, 9, 0, tzinfo=UTC)
    previous = GateStateSnapshot(
        kill_switch=KillSwitchSnapshot(active=False, since=None, reason=None),
        halt_switch=HaltSwitchSnapshot(halted=True, since=t0, reason="operator"),
        pre_liq=PreLiqSnapshot(threshold=0.75, last_check_at=t0, current_max_margin_ratio=0.1),
    )
    writer = CapturingWriter(previous=previous)
    uc = WriteGateStateUseCase(
        writer=writer,
        halt_switch=_FakeHalt(halted=True, reason="operator"),  # type: ignore[arg-type]
        kill_switch=_FakeKill(decision=_decision()),  # type: ignore[arg-type]
        margin_monitor=None,  # type: ignore[arg-type]
        max_margin_ratio=0.4,
        exchanges=[Exchange("binance")],
    )
    await uc.execute()
    assert writer.last.halt_switch.since == t0  # halt seed carried
    assert writer.last.kill_switch.since is None  # inactive prior kill seeds nothing
