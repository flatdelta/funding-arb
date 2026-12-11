from __future__ import annotations

from pathlib import Path

from guardian.infrastructure.halt_file import GuardianHaltFile


def test_ensure_writes_marked_reason_and_release_removes_it(tmp_path: Path) -> None:
    halt = GuardianHaltFile(tmp_path / "state" / "halt")
    assert not halt.owned()
    assert halt.ensure("naked X") is True
    assert halt.path.read_text() == "guardian: naked X"
    assert halt.owned()
    assert halt.ensure("naked X") is False  # unchanged
    assert halt.ensure("guardian: naked X plus") is False  # reason updated, state not changed
    assert halt.path.read_text() == "guardian: naked X plus"
    assert halt.release() is True
    assert not halt.path.exists()
    assert halt.release() is False


def test_never_touches_an_operator_halt(tmp_path: Path) -> None:
    path = tmp_path / "halt"
    path.write_text("manual halt from ssh")
    halt = GuardianHaltFile(path)
    assert halt.ensure("naked X") is False
    assert path.read_text() == "manual halt from ssh"
    assert not halt.owned()
    assert halt.release() is False
    assert path.exists()


def test_release_tolerates_a_race_with_resume(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "halt"
    halt = GuardianHaltFile(path)
    halt.ensure("x")
    original = Path.unlink

    def _vanish(self: Path, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        original(self)
        raise FileNotFoundError

    monkeypatch.setattr(Path, "unlink", _vanish)
    assert halt.release() is True
