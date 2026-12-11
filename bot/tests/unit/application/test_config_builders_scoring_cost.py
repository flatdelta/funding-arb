"""The scoring cost knobs parse the same way for the bot and the backtester."""

from __future__ import annotations

import pytest

from bot.application.config_builders import build_filter_config, build_scoring_config


def test_defaults_are_the_legacy_scorer() -> None:
    assert build_filter_config({}).scoring_cost_model == "static"
    assert build_scoring_config({}).exit_cost_enabled is False


def test_knobs_parse() -> None:
    assert build_filter_config({"scoring_cost_model": "book_impact"}).scoring_cost_model == "book_impact"
    assert build_scoring_config({"scoring_exit_cost_enabled": True}).exit_cost_enabled is True


def test_unknown_cost_model_is_refused() -> None:
    with pytest.raises(ValueError, match="scoring_cost_model"):
        build_filter_config({"scoring_cost_model": "empirical"})
