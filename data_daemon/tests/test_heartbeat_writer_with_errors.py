"""JsonHeartbeatWriter - additive ``errors_last_hour`` field."""

from __future__ import annotations

from pathlib import Path

import orjson

from data_daemon.domain.models import Heartbeat
from data_daemon.infrastructure.persistence.json_heartbeat_writer import JsonHeartbeatWriter


def test_legacy_payload_when_errors_last_hour_is_none(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    JsonHeartbeatWriter(str(path)).write(
        Heartbeat(ts="2026-05-06T12:00:00+00:00", tick=1, cex=["binance"], dex=["aster"])
    )
    payload = orjson.loads(path.read_bytes())
    assert "errors_last_hour" not in payload
    assert set(payload) == {"ts", "tick", "cex", "dex"}


def test_errors_payload_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    errors = {
        "binance": {"rate_limit": 2, "timeout": 1, "validation": 0, "generic": 0},
        "okx": {"rate_limit": 0, "timeout": 0, "validation": 0, "generic": 1},
    }
    JsonHeartbeatWriter(str(path)).write(
        Heartbeat(
            ts="2026-05-06T12:00:00+00:00",
            tick=1,
            cex=["binance", "okx"],
            dex=[],
            errors_last_hour=errors,
        )
    )
    payload = orjson.loads(path.read_bytes())
    assert payload["errors_last_hour"] == errors


def test_empty_errors_dict_still_emitted(tmp_path: Path) -> None:
    """Empty dict signals "errors module is wired but no failures recorded"."""
    path = tmp_path / "heartbeat.json"
    JsonHeartbeatWriter(str(path)).write(
        Heartbeat(
            ts="2026-05-06T12:00:00+00:00",
            tick=1,
            cex=[],
            dex=[],
            errors_last_hour={},
        )
    )
    payload = orjson.loads(path.read_bytes())
    assert payload["errors_last_hour"] == {}
