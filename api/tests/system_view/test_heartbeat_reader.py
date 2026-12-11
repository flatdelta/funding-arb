from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson

from api.system_view.infrastructure.heartbeat_reader import HeartbeatReader


def _write(path: Path, payload: object) -> None:
    path.write_bytes(orjson.dumps(payload))


def test_reader_returns_view_when_file_exists(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    ts = datetime.now(UTC)
    _write(
        path,
        {"ts": ts.isoformat(), "tick": 7, "cex": ["binance"], "dex": ["aster"]},
    )
    view = HeartbeatReader(path).read()

    assert view.ts is not None
    assert view.tick == 7
    assert view.cex == ("binance",)
    assert view.dex == ("aster",)
    assert view.parse_error is False
    assert view.errors_last_hour is None  # backward-compat field absent


def test_reader_marks_old_heartbeat_stale(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    old = datetime.now(UTC) - timedelta(seconds=600)
    _write(path, {"ts": old.isoformat(), "tick": 1, "cex": [], "dex": []})

    view = HeartbeatReader(path, stale_threshold_seconds=180).read()
    assert view.stale is True
    assert view.age_seconds is not None
    assert view.age_seconds > 180


def test_reader_returns_unknown_when_file_missing(tmp_path: Path) -> None:
    view = HeartbeatReader(tmp_path / "nope.json").read()
    assert view.ts is None
    assert view.stale is True
    assert view.parse_error is False


def test_reader_handles_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not json}")
    view = HeartbeatReader(path).read()
    assert view.parse_error is True
    assert view.ts is None
    assert view.stale is True


def test_reader_handles_missing_required_field(tmp_path: Path) -> None:
    path = tmp_path / "incomplete.json"
    _write(path, {"tick": 1})  # no ts
    view = HeartbeatReader(path).read()
    assert view.parse_error is True


def test_reader_includes_errors_when_present(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    _write(
        path,
        {
            "ts": datetime.now(UTC).isoformat(),
            "tick": 1,
            "cex": [],
            "dex": [],
            "errors_last_hour": {"binance": {"rate_limit": 5, "timeout": 2}},
        },
    )
    view = HeartbeatReader(path).read()
    assert view.errors_last_hour == {"binance": {"rate_limit": 5, "timeout": 2}}


def test_reader_drops_errors_with_invalid_shape(tmp_path: Path) -> None:
    """Daemon writes garbage in errors_last_hour - we degrade gracefully, not crash."""
    path = tmp_path / "heartbeat.json"
    _write(
        path,
        {
            "ts": datetime.now(UTC).isoformat(),
            "tick": 1,
            "cex": [],
            "dex": [],
            "errors_last_hour": {"binance": "not-a-dict"},
        },
    )
    view = HeartbeatReader(path).read()
    assert view.errors_last_hour is None
    assert view.parse_error is False  # the rest of the heartbeat is fine


def test_reader_parses_errors_by_window(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    _write(
        path,
        {
            "ts": datetime.now(UTC).isoformat(),
            "tick": 1,
            "cex": [],
            "dex": [],
            "errors_last_hour": {"binance": {"rate_limit": 1, "timeout": 0}},
            "errors_by_window": {
                "1h": {"binance": {"rate_limit": 1, "timeout": 0}},
                "4h": {"binance": {"rate_limit": 3, "timeout": 1}},
                "24h": {"binance": {"rate_limit": 9, "timeout": 4}},
                "7d": {"binance": {"rate_limit": 21, "timeout": 5}},
            },
        },
    )
    view = HeartbeatReader(path).read()
    assert view.errors_by_window is not None
    assert view.errors_by_window["24h"]["binance"]["rate_limit"] == 9
    assert set(view.errors_by_window) == {"1h", "4h", "24h", "7d"}


def test_reader_drops_malformed_errors_by_window(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    _write(
        path,
        {
            "ts": datetime.now(UTC).isoformat(),
            "tick": 1,
            "cex": [],
            "dex": [],
            "errors_by_window": {"1h": "not-a-dict"},
        },
    )
    view = HeartbeatReader(path).read()
    assert view.errors_by_window is None
    assert view.parse_error is False


def test_reader_derives_phase_elapsed_from_the_start_stamp(tmp_path: Path) -> None:
    """Elapsed is computed here, not read off the file."""
    path = tmp_path / "heartbeat.json"
    now = datetime.now(UTC)
    _write(
        path,
        {
            "ts": now.isoformat(),
            "tick": 4288,
            "cex": [],
            "dex": [],
            "phase": "liquidity",
            "phase_started_at": (now - timedelta(seconds=412)).isoformat(),
            "phase_overruns": 2,
            "last_overrun_phase": "liquidity",
            "last_overrun_ts": (now - timedelta(minutes=30)).isoformat(),
        },
    )

    view = HeartbeatReader(path).read(now=now)

    assert view.phase == "liquidity"
    assert view.phase_elapsed_seconds == 412.0
    assert view.phase_overruns == 2
    assert view.last_overrun_phase == "liquidity"
    assert view.last_overrun_ts is not None


def test_reader_reports_no_elapsed_while_idle(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    now = datetime.now(UTC)
    _write(
        path,
        {"ts": now.isoformat(), "tick": 9, "cex": [], "dex": [], "phase": "idle"},
    )

    view = HeartbeatReader(path).read(now=now)

    assert view.phase == "idle"
    assert view.phase_elapsed_seconds is None


def test_reader_treats_a_malformed_phase_stamp_as_absent(tmp_path: Path) -> None:
    """Absent, never now(): a garbage stamp read as 'just started' would report a stuck phase as
    healthy.
    """
    path = tmp_path / "heartbeat.json"
    now = datetime.now(UTC)
    _write(
        path,
        {
            "ts": now.isoformat(),
            "tick": 9,
            "cex": [],
            "dex": [],
            "phase": "liquidity",
            "phase_started_at": "not-a-timestamp",
            "last_overrun_ts": "also-not-a-timestamp",
        },
    )

    view = HeartbeatReader(path).read(now=now)

    assert view.phase_elapsed_seconds is None
    assert view.last_overrun_ts is None
