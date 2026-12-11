"""The treasury top-up EV gate is off unless configured, lane costs merge over defaults."""

from __future__ import annotations

from decimal import Decimal

from bot.application.services.funding_economics import DEFAULT_LANE_COSTS_USD
from bot.infrastructure.config.loader import build_app_settings
from bot.tests.unit.di.test_config_loader import SAMPLE_CONFIG


def test_gate_off_and_default_lane_costs() -> None:
    settings = build_app_settings(dict(SAMPLE_CONFIG))
    assert settings.treasury_funding_ev_gate_enabled is False
    assert dict(settings.treasury_lane_cost_usd) == dict(DEFAULT_LANE_COSTS_USD)


def test_configured_lane_costs_override_per_venue() -> None:
    settings = build_app_settings(
        {
            **SAMPLE_CONFIG,
            "treasury_funding_ev_gate_enabled": True,
            "treasury_lane_cost_usd": {"lighter": 0.8, "kucoin": "1.5"},
        }
    )
    assert settings.treasury_funding_ev_gate_enabled is True
    assert settings.treasury_lane_cost_usd["lighter"] == Decimal("0.8")
    assert settings.treasury_lane_cost_usd["kucoin"] == Decimal("1.5")
    assert settings.treasury_lane_cost_usd["aster"] == DEFAULT_LANE_COSTS_USD["aster"]
