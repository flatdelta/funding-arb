"""JsonGateStateWriter - atomic JSON snapshot of bot gate state."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import orjson
import pytest

from bot.application.dto.gate_state import (
    GateStateSnapshot,
    HaltSwitchSnapshot,
    KillSwitchSnapshot,
    PreLiqSnapshot,
)
from bot.infrastructure.safety.json_gate_state_writer import JsonGateStateWriter


_NOW = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)


def _snapshot(
    *,
    kill_active: bool = False,
    halt_halted: bool = False,
    last_check: datetime = _NOW,
    threshold: float = 0.4,
    current_max: float | None = 0.32,
    kill_reason: str | None = None,
    halt_reason: str | None = None,
) -> GateStateSnapshot:
    return GateStateSnapshot(
        kill_switch=KillSwitchSnapshot(active=kill_active, since=None, reason=kill_reason),
        halt_switch=HaltSwitchSnapshot(halted=halt_halted, since=None, reason=halt_reason),
        pre_liq=PreLiqSnapshot(
            threshold=threshold,
            last_check_at=last_check,
            current_max_margin_ratio=current_max,
        ),
    )


@pytest.mark.asyncio
async def test_writer_emits_three_blocks(tmp_path: Path) -> None:
    path = tmp_path / "gate_state.json"
    writer = JsonGateStateWriter(path)

    await writer.write(_snapshot())

    payload = orjson.loads(path.read_bytes())
    assert set(payload) == {"kill_switch", "halt_switch", "pre_liq"}
    assert set(payload["kill_switch"]) == {"active", "since", "reason", "reasons"}
    assert set(payload["halt_switch"]) == {"halted", "since", "reason"}
    assert set(payload["pre_liq"]) == {"threshold", "last_check_at", "current_max_margin_ratio", "unsafe_exchanges"}


@pytest.mark.asyncio
async def test_writer_round_trips_active_kill(tmp_path: Path) -> None:
    path = tmp_path / "gate_state.json"
    await JsonGateStateWriter(path).write(
        _snapshot(kill_active=True, kill_reason="margin_critical"),
    )
    payload = orjson.loads(path.read_bytes())
    assert payload["kill_switch"] == {
        "active": True,
        "since": None,
        "reason": "margin_critical",
        "reasons": [],
    }


@pytest.mark.asyncio
async def test_writer_serialises_iso_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "gate_state.json"
    await JsonGateStateWriter(path).write(_snapshot(last_check=_NOW))
    payload = orjson.loads(path.read_bytes())
    # API reader uses datetime.fromisoformat so any ISO-8601 with offset works.
    assert payload["pre_liq"]["last_check_at"] == _NOW.isoformat()


@pytest.mark.asyncio
async def test_writer_handles_null_current_ratio(tmp_path: Path) -> None:
    """No open positions -> current_max_margin_ratio is null."""
    path = tmp_path / "gate_state.json"
    await JsonGateStateWriter(path).write(_snapshot(current_max=None))
    payload = orjson.loads(path.read_bytes())
    assert payload["pre_liq"]["current_max_margin_ratio"] is None


@pytest.mark.asyncio
async def test_writer_atomic_replace(tmp_path: Path) -> None:
    """Write twice - second call must overwrite cleanly, no .tmp residue."""
    path = tmp_path / "gate_state.json"
    writer = JsonGateStateWriter(path)
    await writer.write(_snapshot(current_max=0.10))
    await writer.write(_snapshot(current_max=0.55))
    payload = orjson.loads(path.read_bytes())
    assert payload["pre_liq"]["current_max_margin_ratio"] == 0.55
    # Tempfile must not linger
    assert not path.with_name(path.name + ".tmp").exists()


@pytest.mark.asyncio
async def test_writer_creates_parent_dir(tmp_path: Path) -> None:
    path = tmp_path / "subdir" / "nested" / "gate_state.json"
    JsonGateStateWriter(path)  # constructor creates parents
    assert path.parent.exists()


@pytest.mark.asyncio
async def test_read_previous_round_trips_and_tolerates_absence(tmp_path) -> None:
    from datetime import UTC, datetime

    from shared.json_contracts import (
        GateStateSnapshot,
        HaltSwitchSnapshot,
        KillSwitchSnapshot,
        PreLiqSnapshot,
    )

    writer = JsonGateStateWriter(tmp_path / "gates.json")
    assert await writer.read_previous() is None  # no file yet

    t0 = datetime(2026, 8, 5, 2, 57, tzinfo=UTC)
    snap = GateStateSnapshot(
        kill_switch=KillSwitchSnapshot(active=True, since=t0, reason="r", reasons=("r",)),
        halt_switch=HaltSwitchSnapshot(halted=False, since=None, reason=None),
        pre_liq=PreLiqSnapshot(
            threshold=0.75, last_check_at=t0, current_max_margin_ratio=0.5, unsafe_exchanges=("lighter",)
        ),
    )
    await writer.write(snap)
    back = await writer.read_previous()
    assert back is not None
    assert back.kill_switch.since == t0
    assert back.pre_liq.unsafe_exchanges == ("lighter",)

    (tmp_path / "gates.json").write_text("{broken")
    assert await writer.read_previous() is None  # parse failure = no previous
