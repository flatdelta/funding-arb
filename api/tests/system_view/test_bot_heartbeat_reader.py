"""BotHeartbeatReader unit tests - server-derived liveness + stale downgrade."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson

from api.system_view.infrastructure.bot_heartbeat_reader import BotHeartbeatReader
from api.tests.system_view.conftest import TEST_MODE, make_bot_heartbeat_registry


_NOW = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)


def _write(path: Path, **fields: object) -> Path:
    payload: dict[str, object] = {"ts": _NOW.isoformat(), "state": "running"}
    payload.update(fields)
    path.write_bytes(orjson.dumps(payload))
    return path


def _read(path: Path, *, now: datetime = _NOW, stale_threshold_seconds: int = 90):
    return BotHeartbeatReader(
        make_bot_heartbeat_registry(path),
        stale_threshold_seconds=stale_threshold_seconds,
    ).read(TEST_MODE, now=now)


# Unavailable / graceful degradation


def test_missing_file_is_unavailable_unknown(tmp_path: Path) -> None:
    view = _read(tmp_path / "absent.json")
    assert view.available is False
    assert view.state == "unknown"
    assert view.stale is True
    assert view.ts is None
    assert view.age_seconds is None
    assert view.stale_threshold_seconds == 90


def test_malformed_json_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    path.write_text("not json")
    view = _read(path)
    assert view.available is False
    assert view.state == "unknown"


def test_missing_required_field_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    path.write_bytes(orjson.dumps({"state": "running"}))  # no ts
    assert _read(path).available is False


def test_non_iso_ts_is_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    path.write_bytes(orjson.dumps({"ts": "not-a-timestamp", "state": "running"}))
    assert _read(path).available is False


# Fresh states pass through


def test_fresh_running(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json", loop_tick=5, uptime_seconds=60, version="1.0"))
    assert view.available is True
    assert view.state == "running"
    assert view.stale is False
    assert view.age_seconds == 0.0
    assert view.loop_tick == 5
    assert view.uptime_seconds == 60
    assert view.version == "1.0"


def test_fresh_halted_passes_through(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json", state="halted", detail="operator halt"))
    assert view.state == "halted"
    assert view.detail == "operator halt"


def test_fresh_stopped_passes_through(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json", state="stopped", detail="shutdown_signal"))
    assert view.state == "stopped"
    assert view.stale is False


def test_fresh_starting_passes_through(tmp_path: Path) -> None:
    assert _read(_write(tmp_path / "hb.json", state="starting")).state == "starting"


def test_unrecognised_state_maps_to_unknown(tmp_path: Path) -> None:
    assert _read(_write(tmp_path / "hb.json", state="banana")).state == "unknown"


# Phase-timeout telemetry


def test_phase_timeout_fields_pass_through(tmp_path: Path) -> None:
    view = _read(
        _write(
            tmp_path / "hb.json",
            phase_timeouts=3,
            last_phase_timeout_ts=_NOW.isoformat(),
            last_phase_timeout_phase="scan",
        )
    )
    assert view.phase_timeouts == 3
    assert view.last_phase_timeout_ts == _NOW
    assert view.last_phase_timeout_phase == "scan"


def test_phase_timeout_fields_absent_for_older_bot(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json"))
    assert view.phase_timeouts is None
    assert view.last_phase_timeout_ts is None
    assert view.last_phase_timeout_phase is None


def test_malformed_phase_timeout_ts_does_not_fail_view(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json", phase_timeouts=1, last_phase_timeout_ts="not-a-ts"))
    assert view.available is True
    assert view.phase_timeouts == 1
    assert view.last_phase_timeout_ts is None


# Staleness + downgrade (the core value)


def test_stale_running_downgraded_to_unknown(tmp_path: Path) -> None:
    # 120 s old, threshold 90 s -> the process stopped writing -> unknown.
    view = _read(_write(tmp_path / "hb.json", state="running"), now=_NOW + timedelta(seconds=120))
    assert view.stale is True
    assert view.state == "unknown"
    assert view.age_seconds == 120.0


def test_stale_halted_downgraded_to_unknown(tmp_path: Path) -> None:
    view = _read(_write(tmp_path / "hb.json", state="halted"), now=_NOW + timedelta(seconds=200))
    assert view.state == "unknown"


def test_stale_stopped_stays_stopped(tmp_path: Path) -> None:
    # A clean stop is expected to go stale - the UI should still read "stopped",
    # not "unknown".
    view = _read(_write(tmp_path / "hb.json", state="stopped"), now=_NOW + timedelta(seconds=999))
    assert view.stale is True
    assert view.state == "stopped"


def test_not_yet_stale_at_threshold_boundary(tmp_path: Path) -> None:
    # Exactly at threshold is not stale (strict > in the reader).
    view = _read(_write(tmp_path / "hb.json"), now=_NOW + timedelta(seconds=90))
    assert view.stale is False
    assert view.state == "running"
