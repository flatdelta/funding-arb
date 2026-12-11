"""Tests for FileHaltSwitch - real filesystem with tmp_path."""

from __future__ import annotations

from pathlib import Path

import pytest

from bot.infrastructure.safety.file_halt_switch import FileHaltSwitch, default_halt_path


@pytest.fixture
def halt_path(tmp_path: Path) -> Path:
    return tmp_path / "halt"


@pytest.mark.asyncio
async def test_not_halted_when_file_absent(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    assert await sw.is_halted() is False
    assert await sw.reason() is None


@pytest.mark.asyncio
async def test_halt_creates_file_with_reason(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    await sw.halt(reason="manual test halt")

    assert halt_path.exists()
    assert await sw.is_halted() is True
    assert await sw.reason() == "manual test halt"


@pytest.mark.asyncio
async def test_resume_deletes_file(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    await sw.halt(reason="x")
    await sw.resume()

    assert halt_path.exists() is False
    assert await sw.is_halted() is False
    assert await sw.reason() is None


@pytest.mark.asyncio
async def test_resume_is_idempotent(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    # Already resumed (file never existed) - resume() must not raise
    await sw.resume()
    await sw.resume()
    assert await sw.is_halted() is False


@pytest.mark.asyncio
async def test_halt_creates_parent_dir(tmp_path: Path) -> None:
    nested = tmp_path / "state" / "kill" / "halt"
    sw = FileHaltSwitch(nested)
    await sw.halt(reason="parent missing")
    assert nested.exists()


@pytest.mark.asyncio
async def test_halt_reason_overwritten_on_second_halt(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    await sw.halt(reason="first reason")
    await sw.halt(reason="updated reason")
    assert await sw.reason() == "updated reason"


@pytest.mark.asyncio
async def test_empty_reason_becomes_halted_sentinel(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    await sw.halt(reason="")
    # File exists so is_halted True; reason falls back to 'halted' default
    assert await sw.is_halted() is True
    assert await sw.reason() == "halted"


@pytest.mark.asyncio
async def test_externally_touched_file_halts_the_bot(halt_path: Path) -> None:
    """Operator touches the halt file via SSH - bot must respect it."""
    halt_path.write_text("halted via ssh", encoding="utf-8")
    sw = FileHaltSwitch(halt_path)
    assert await sw.is_halted() is True
    assert await sw.reason() == "halted via ssh"


def test_path_property_exposed(halt_path: Path) -> None:
    sw = FileHaltSwitch(halt_path)
    assert sw.path == halt_path


def test_default_halt_path_env_override(monkeypatch, tmp_path) -> None:
    custom = str(tmp_path / "my_halt")
    monkeypatch.setenv("FUNDING_ARB_HALT_FILE", custom)
    assert default_halt_path() == custom


def test_default_halt_path_fallback(monkeypatch) -> None:
    monkeypatch.delenv("FUNDING_ARB_HALT_FILE", raising=False)
    assert default_halt_path() == "halt"
