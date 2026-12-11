"""CLI seams that run without venues: healthcheck, replay, env parsing, report printing."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from guardian import __main__ as entry
from guardian.application.guardian import PollReport
from guardian.application.settings import GuardianSettings
from guardian.domain.exposure import BookLeg, BookRead, Finding, FindingKind, VenueLeg, VenueRead


FIXTURES = sorted((Path(__file__).parent / "fixtures" / "scenarios").glob("*.json"))


def _stamp(path: Path, *, age_sec: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(datetime.now(UTC).timestamp() - age_sec))


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    beat, sight = tmp_path / "beat", tmp_path / "sight"
    monkeypatch.setattr(entry, "_HEARTBEAT", beat)
    monkeypatch.setattr(entry, "_SIGHT_OK", sight)
    return beat, sight


class TestHealthcheck:
    def test_fresh_heartbeat_and_sight_is_ok(self, paths: tuple[Path, Path]) -> None:
        beat, sight = paths
        _stamp(beat, age_sec=10)
        _stamp(sight, age_sec=60)
        result = CliRunner().invoke(entry.healthcheck, [])
        assert result.exit_code == 0 and "ok" in result.output

    def test_missing_and_stale_heartbeat(self, paths: tuple[Path, Path]) -> None:
        beat, _ = paths
        assert "no guardian heartbeat" in str(CliRunner().invoke(entry.healthcheck, []).exception)
        _stamp(beat, age_sec=1000)
        assert "stale" in str(CliRunner().invoke(entry.healthcheck, []).exception)

    def test_alive_but_blind(self, paths: tuple[Path, Path]) -> None:
        beat, sight = paths
        _stamp(beat, age_sec=10)
        assert "never seen" in str(CliRunner().invoke(entry.healthcheck, []).exception)
        _stamp(sight, age_sec=3600)
        assert "blind" in str(CliRunner().invoke(entry.healthcheck, ["--max-sight-age-sec", "900"]).exception)
        assert CliRunner().invoke(entry.healthcheck, ["--max-sight-age-sec", "0"]).exit_code == 0


class TestReplayCommand:
    def test_replays_all_scenarios(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(
            entry.cli, ["--config", str(tmp_path / "absent.json"), "replay", *map(str, FIXTURES)]
        )
        assert result.exit_code == 0, result.output
        assert result.output.count("all raised") == 4
        assert "MRVL" in result.output

    def test_missing_expectation_fails(self, tmp_path: Path) -> None:
        fx = tmp_path / "bad.json"
        fx.write_text(
            json.dumps({"now": "2026-01-01T00:00:00+00:00", "reads": [{"venue": "a"}], "expect": ["naked:*:X"]})
        )
        result = CliRunner().invoke(entry.cli, ["--config", str(tmp_path / "absent.json"), "replay", str(fx)])
        assert result.exit_code == 1
        assert "MISSING expected findings: ['naked:*:X']" in result.output


def test_load_env_file_parses_without_a_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env.live"
    env.write_text('# comment\nexport A=1\nB="two<three"\nC=\'x\'\nnot-a-pair\n')
    monkeypatch.delenv("A", raising=False)
    monkeypatch.setenv("B", "already")
    monkeypatch.delenv("C", raising=False)
    entry._load_env_file(str(env))
    import os

    assert os.environ["A"] == "1" and os.environ["B"] == "already" and os.environ["C"] == "x"
    entry._load_env_file(str(tmp_path / "missing"))  # no-op


def test_merge_bot_config(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"trading_dex": ["aster"], "trading_cex": ["okx"]}))
    merged = entry._merge_bot_config(GuardianSettings(venues=("phemex",), bot_config_path=str(cfg)))
    assert merged.venues == ("phemex", "aster", "okx")
    assert entry._merge_bot_config(GuardianSettings(venues=("a",), bot_config_path=None)).venues == ("a",)
    assert entry._merge_bot_config(GuardianSettings(venues=("a",), bot_config_path=str(tmp_path / "nope"))).venues == (
        "a",
    )


def test_cli_group_loads_config_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config_guardian.json").write_text(
        json.dumps({"mode": "unit", "venues": ["a"], "bot_config_path": None})
    )
    (tmp_path / ".env.unit").write_text("GUARDIAN_TEST_VAR=1\n")
    monkeypatch.delenv("GUARDIAN_TEST_VAR", raising=False)
    result = CliRunner().invoke(entry.cli, ["replay"])
    assert result.exit_code == 0
    import os

    assert os.environ.get("GUARDIAN_TEST_VAR") == "1"


def test_no_halt_switch_is_inert() -> None:
    switch = entry._NoHalt()
    assert switch.ensure("x") is False and switch.release() is False and switch.owned() is False


async def test_close_all_tolerates_missing_and_failing_close() -> None:
    class _Bad:
        async def close(self) -> None:
            raise RuntimeError("boom")

    class _Good:
        closed = False

        async def close(self) -> None:
            self.closed = True

    good = _Good()
    await entry._close_all([object(), _Bad(), good])
    assert good.closed


def test_stamp_quietly_swallows_os_errors(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("x")
    entry._stamp_quietly(blocked / "child")  # parent is a file -> OSError
    entry._stamp_quietly(tmp_path / "ok")
    assert (tmp_path / "ok").exists()


def test_print_report_covers_every_branch(capsys: pytest.CaptureFixture[str]) -> None:
    report = PollReport(
        reads=(
            VenueRead("aster", (VenueLeg("aster", "X", Decimal("1"), mark_price=Decimal("2")),)),
            VenueRead("okx", ok=False, error="timeout"),
        ),
        book=BookRead(legs=(BookLeg("p-123456789", "aster", "X", Decimal(1)),)),
        findings=(Finding(kind=FindingKind.NAKED, symbol="X", detail="d"),),
        events=(),
        halted=True,
        halt_changed=True,
        errors=("churn query failed",),
    )
    entry._print_report(report)
    out = capsys.readouterr().out
    assert "UNREADABLE (timeout)" in out and "FINDING naked" in out and "error: churn query failed" in out
    empty = PollReport(
        reads=(), book=BookRead(ok=False, error="down"), findings=(), events=(), halted=False, halt_changed=False
    )
    entry._print_report(empty)
    assert "findings: none" in capsys.readouterr().out
