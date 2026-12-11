"""Tests for the healthcheck function."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pytest

from data_daemon.healthcheck import check_health


@pytest.fixture
def hb_path(tmp_path: Path) -> Path:
    return tmp_path / "heartbeat.json"


def _write_hb(path: Path, ts: datetime, tick: int = 1) -> None:
    path.write_bytes(orjson.dumps({"ts": ts.isoformat(), "tick": tick}))


class TestCheckHealth:
    def test_healthy(self, hb_path: Path) -> None:
        _write_hb(hb_path, datetime.now(UTC))
        assert check_health(str(hb_path), 300) == 0

    def test_missing_file(self, tmp_path: Path) -> None:
        assert check_health(str(tmp_path / "nope.json"), 300) == 1

    def test_malformed_file(self, hb_path: Path) -> None:
        hb_path.write_text("not json")
        assert check_health(str(hb_path), 300) == 2

    def test_stale_heartbeat(self, hb_path: Path) -> None:
        old = datetime.now(UTC) - timedelta(seconds=600)
        _write_hb(hb_path, old)
        assert check_health(str(hb_path), 300) == 3

    def test_just_within_threshold(self, hb_path: Path) -> None:
        recent = datetime.now(UTC) - timedelta(seconds=200)
        _write_hb(hb_path, recent)
        assert check_health(str(hb_path), 300) == 0
