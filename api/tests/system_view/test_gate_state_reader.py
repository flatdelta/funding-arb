"""GateStateReader unit tests - graceful degradation when bot hasn't shipped writer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson

from api.system_view.infrastructure.gate_state_reader import GateStateReader
from api.tests.system_view.conftest import TEST_MODE, make_gate_state_registry


def _read(path: Path, *, stale_threshold_seconds: int = 300):
    return GateStateReader(
        make_gate_state_registry(path),
        stale_threshold_seconds=stale_threshold_seconds,
    ).read(TEST_MODE)


def test_returns_unavailable_when_file_missing(tmp_path: Path) -> None:
    """Bot's GateStateWriter not shipped yet - reader must degrade, not crash."""
    view = _read(tmp_path / "absent.json")
    assert view.available is False
    assert view.stale is True


def test_returns_view_when_file_exists(tmp_path: Path) -> None:
    path = tmp_path / "gates.json"
    payload = {
        "kill_switch": {
            "active": True,
            "since": "2026-05-05T10:00:00+00:00",
            "reason": "manual",
        },
        "halt_switch": {"halted": False, "since": None, "reason": None},
        "pre_liq": {
            "threshold": 0.4,
            "last_check_at": datetime.now(UTC).isoformat(),
            "current_max_margin_ratio": 0.32,
        },
    }
    path.write_bytes(orjson.dumps(payload))

    view = _read(path)
    assert view.available is True
    assert view.stale is False
    assert view.kill_switch is not None
    assert view.kill_switch["active"] is True


def test_marks_stale_when_last_check_old(tmp_path: Path) -> None:
    path = tmp_path / "gates.json"
    old = datetime.now(UTC) - timedelta(seconds=600)
    path.write_bytes(
        orjson.dumps(
            {
                "kill_switch": {"active": False},
                "halt_switch": {"halted": False},
                "pre_liq": {"threshold": 0.4, "last_check_at": old.isoformat()},
            }
        )
    )
    view = _read(path, stale_threshold_seconds=300)
    assert view.stale is True


def test_marks_stale_when_pre_liq_missing(tmp_path: Path) -> None:
    """Backward-compat: early bot version writes only switches, no pre_liq."""
    path = tmp_path / "gates.json"
    path.write_bytes(
        orjson.dumps(
            {
                "kill_switch": {"active": False},
                "halt_switch": {"halted": False},
            }
        )
    )
    view = _read(path)
    assert view.available is True
    assert view.pre_liq is None
    assert view.stale is True


def test_handles_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "gates.json"
    path.write_text("{garbage}")
    view = _read(path)
    assert view.available is False
    assert view.stale is True


def test_handles_non_object_root(tmp_path: Path) -> None:
    path = tmp_path / "gates.json"
    path.write_bytes(orjson.dumps([]))
    view = _read(path)
    assert view.available is False


def test_handles_invalid_last_check_at(tmp_path: Path) -> None:
    path = tmp_path / "gates.json"
    path.write_bytes(
        orjson.dumps(
            {
                "kill_switch": {"active": False},
                "halt_switch": {"halted": False},
                "pre_liq": {"threshold": 0.4, "last_check_at": "not-an-iso-string"},
            }
        )
    )
    view = _read(path)
    assert view.available is True
    assert view.stale is True
