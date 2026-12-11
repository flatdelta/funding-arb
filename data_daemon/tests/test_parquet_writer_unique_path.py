"""Deterministic coverage for ``_unique_path``'s collision suffixing."""

from __future__ import annotations

from pathlib import Path

from data_daemon.infrastructure.persistence.parquet_writer import _unique_path


def test_no_collision_returns_target_unchanged(tmp_path: Path) -> None:
    target = tmp_path / "data.parquet"
    assert _unique_path(target) == target


def test_single_collision_appends_suffix_1(tmp_path: Path) -> None:
    target = tmp_path / "data.parquet"
    target.touch()
    assert _unique_path(target) == tmp_path / "data_1.parquet"


def test_double_collision_increments_to_suffix_2(tmp_path: Path) -> None:
    # target and target_1 both exist -> the loop must advance past _1 to _2.
    target = tmp_path / "data.parquet"
    target.touch()
    (tmp_path / "data_1.parquet").touch()
    assert _unique_path(target) == tmp_path / "data_2.parquet"
