"""Partition-window filtering for the prices and liquidity loaders."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from backtester.data.historical_data import _partition_files_in_window


def _fake(tmp_path: Path, days: list[str]) -> list[Path]:
    out = []
    for d in days:
        part = tmp_path / f"dt={d}"
        part.mkdir()
        f = part / "cycle.parquet"
        f.touch()
        out.append(f)
    return sorted(out)


class TestPartitionWindow:
    def test_none_window_loads_everything(self, tmp_path) -> None:
        files = _fake(tmp_path, ["2026-04-22", "2026-08-03", "2026-08-21"])
        assert _partition_files_in_window(files, None, pad_before_days=8) == files

    def test_window_drops_out_of_range_partitions(self, tmp_path) -> None:
        files = _fake(tmp_path, ["2026-04-22", "2026-07-01", "2026-08-03", "2026-08-21", "2026-08-30"])
        window = (datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 21, tzinfo=UTC))
        kept = _partition_files_in_window(files, window, pad_before_days=1)
        # pads reach 08-02..08-22; of the fabricated days only 03 and 21 qualify
        assert {f.parent.name for f in kept} == {"dt=2026-08-03", "dt=2026-08-21"}

    def test_padding_keeps_the_lookback_partitions(self, tmp_path) -> None:
        files = _fake(tmp_path, ["2026-07-25", "2026-07-26", "2026-08-03"])
        window = (datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 3, tzinfo=UTC))
        kept = _partition_files_in_window(files, window, pad_before_days=8)
        # 8 days back from 08-03 reaches 07-26 but not 07-25
        assert {f.parent.name for f in kept} == {"dt=2026-07-26", "dt=2026-08-03"}

    def test_non_partition_parents_are_kept(self, tmp_path) -> None:
        loose = tmp_path / "stray.parquet"
        loose.touch()
        window = (datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 4, tzinfo=UTC))
        assert _partition_files_in_window([loose], window, pad_before_days=1) == [loose]
