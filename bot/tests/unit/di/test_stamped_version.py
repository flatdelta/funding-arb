"""The heartbeat's `version` must distinguish a build id from its absence."""

from __future__ import annotations

import pytest

from bot.di.providers.use_cases import _stamped_version


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_VERSION", raising=False)
    monkeypatch.delenv("GIT_REVISION", raising=False)


def test_a_real_revision_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_REVISION", "7aae1d3")
    assert _stamped_version() == "7aae1d3"


def test_bot_version_wins_over_the_git_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_VERSION", "v2.0")
    monkeypatch.setenv("GIT_REVISION", "7aae1d3")
    assert _stamped_version() == "v2.0"


@pytest.mark.parametrize("value", ["unknown", ""])
def test_the_placeholder_is_absence_not_a_version(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_REVISION", value)
    assert _stamped_version() is None


def test_no_stamp_at_all_is_absence() -> None:
    assert _stamped_version() is None
