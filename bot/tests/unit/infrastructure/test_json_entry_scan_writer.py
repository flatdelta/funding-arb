"""The last scan for entries reaches its reader whole, or not at all."""

from __future__ import annotations

from pathlib import Path

import orjson

from bot.infrastructure.safety.json_entry_scan_writer import JsonEntryScanWriter
from shared.json_contracts import EntryScanSnapshot, entry_scan_from_payload


SCAN = EntryScanSnapshot(
    ts="2026-12-26T12:00:00+00:00",
    coins=3,
    venue_pairs=2,
    dropped={"tradability": 6},
    candidates=(),
    holding=0,
    max_positions=6,
    min_score=0.55,
    min_history_hours=14.0,
    min_spread_8h=0.00175,
    max_spread_8h=None,
)


def test_the_file_is_replaced_and_nothing_is_left_behind(tmp_path: Path) -> None:
    path = tmp_path / "data" / "scan.json"
    writer = JsonEntryScanWriter(path)
    writer.write(SCAN)
    writer.write(SCAN)
    assert entry_scan_from_payload(orjson.loads(path.read_bytes())) == SCAN
    assert [p.name for p in path.parent.iterdir()] == ["scan.json"]


def test_a_failed_write_does_not_reach_the_tick(tmp_path: Path) -> None:
    (tmp_path / "data").write_text("a file where the directory should be")
    JsonEntryScanWriter(tmp_path / "data" / "scan.json").write(SCAN)
