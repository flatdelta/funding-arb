"""What the spreads view takes from the engine's config, and from a broken one."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from api.funding_view.application.ports import EngineRules
from api.funding_view.infrastructure.engine_rules_reader import EngineRulesReader


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.json"
    path.write_text(text)
    return path


def test_fees_and_the_history_rule_come_from_the_config(tmp_path: Path) -> None:
    path = _write(tmp_path, json.dumps({"min_rate_history_hours": 14, "cex_taker_fees": {"OKX": 0.0005}}))
    assert EngineRulesReader(path).current() == EngineRules(taker_fees={"okx": 0.0005}, min_rate_history_hours=14.0)


def test_an_edited_config_is_read_again(tmp_path: Path) -> None:
    path = _write(tmp_path, json.dumps({"min_rate_history_hours": 14}))
    reader = EngineRulesReader(path)
    assert reader.current().min_rate_history_hours == 14.0
    path.write_text(json.dumps({"min_rate_history_hours": 6}))
    assert reader.current().min_rate_history_hours == 6.0


@pytest.mark.parametrize(
    "text", ["{not json", "[]", '{"min_rate_history_hours": "soon"}', '{"min_rate_history_hours": true}']
)
def test_an_unusable_config_says_nothing(tmp_path: Path, text: str) -> None:
    assert EngineRulesReader(_write(tmp_path, text)).current() == EngineRules()


def test_no_config_and_a_missing_file_say_nothing(tmp_path: Path) -> None:
    assert EngineRulesReader(None).current() == EngineRules()
    assert EngineRulesReader(tmp_path / "absent.json").current() == EngineRules()
