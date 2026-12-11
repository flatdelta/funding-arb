"""What the reader does when the mode, or its config, is not there."""

from __future__ import annotations

from pathlib import Path

import pytest

from api.api_platform.application.errors import ModeNotConfiguredError
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.capital_view.infrastructure.capital_reader import SimulatedCapitalReader


def test_an_unknown_mode_is_refused_not_answered_empty(tmp_path: Path) -> None:
    reader = SimulatedCapitalReader(BotEngineRegistry({}), {"dry_run": tmp_path / "config.json"})

    with pytest.raises(ModeNotConfiguredError):
        reader.available("testnet")


def test_a_config_that_cannot_be_read_keeps_no_books(tmp_path: Path) -> None:
    """Missing file, unreadable file, or JSON that is not an object: the answer is "this mode keeps no
    books", never a half-read one.
    """
    reader = SimulatedCapitalReader(BotEngineRegistry({}), {"dry_run": tmp_path / "absent.json"})
    assert reader.available("dry_run") is False
    assert reader.epoch("dry_run") is None

    broken = tmp_path / "broken.json"
    broken.write_text("[1, 2, 3]")
    assert SimulatedCapitalReader(BotEngineRegistry({}), {"dry_run": broken}).available("dry_run") is False
