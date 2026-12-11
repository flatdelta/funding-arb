"""JsonBotHeartbeatWriter - atomic JSON snapshot of per-mode bot liveness."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import orjson
import pytest

from bot.infrastructure.safety.json_bot_heartbeat_writer import JsonBotHeartbeatWriter
from shared.json_contracts import BotHeartbeatSnapshot


_TS_ISO = datetime(2026, 7, 6, 12, 0, tzinfo=UTC).isoformat()


def _snapshot(
    *,
    state: str = "running",
    detail: str | None = None,
    loop_tick: int | None = 7,
    uptime_seconds: int | None = 3600,
    version: str | None = "1.4.2",
) -> BotHeartbeatSnapshot:
    return BotHeartbeatSnapshot(
        ts=_TS_ISO,
        state=state,
        detail=detail,
        loop_tick=loop_tick,
        uptime_seconds=uptime_seconds,
        version=version,
    )


@pytest.mark.asyncio
async def test_writer_emits_full_payload(tmp_path: Path) -> None:
    path = tmp_path / "bot_heartbeat_live.json"
    await JsonBotHeartbeatWriter(path).write(_snapshot())
    payload = orjson.loads(path.read_bytes())
    assert payload == {
        "ts": _TS_ISO,
        "state": "running",
        "loop_tick": 7,
        "uptime_seconds": 3600,
        "version": "1.4.2",
    }


@pytest.mark.asyncio
async def test_writer_omits_unset_optionals(tmp_path: Path) -> None:
    path = tmp_path / "bot_heartbeat_live.json"
    await JsonBotHeartbeatWriter(path).write(BotHeartbeatSnapshot(ts=_TS_ISO, state="starting"))
    payload = orjson.loads(path.read_bytes())
    assert payload == {"ts": _TS_ISO, "state": "starting"}


@pytest.mark.asyncio
async def test_writer_carries_error_detail(tmp_path: Path) -> None:
    path = tmp_path / "bot_heartbeat_live.json"
    await JsonBotHeartbeatWriter(path).write(_snapshot(state="error", detail="boom"))
    payload = orjson.loads(path.read_bytes())
    assert payload["state"] == "error"
    assert payload["detail"] == "boom"


@pytest.mark.asyncio
async def test_writer_atomic_replace_no_residue(tmp_path: Path) -> None:
    path = tmp_path / "bot_heartbeat_live.json"
    writer = JsonBotHeartbeatWriter(path)
    await writer.write(_snapshot(loop_tick=1))
    await writer.write(_snapshot(loop_tick=2))
    payload = orjson.loads(path.read_bytes())
    assert payload["loop_tick"] == 2
    assert not path.with_name(path.name + ".tmp").exists()


@pytest.mark.asyncio
async def test_writer_creates_parent_dir(tmp_path: Path) -> None:
    path = tmp_path / "subdir" / "nested" / "bot_heartbeat_live.json"
    JsonBotHeartbeatWriter(path)  # constructor creates parents
    assert path.parent.exists()
