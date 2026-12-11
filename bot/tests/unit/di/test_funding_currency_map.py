from __future__ import annotations

from bot.application.settings import DEFAULT_FUNDING_CURRENCY_BY_VENUE
from bot.infrastructure.config.loader import build_app_settings
from bot.tests.unit.di.test_config_loader import SAMPLE_CONFIG


def test_defaults_stand_when_the_config_is_silent() -> None:
    settings = build_app_settings(dict(SAMPLE_CONFIG))
    assert dict(settings.treasury_funding_currency_by_venue) == dict(DEFAULT_FUNDING_CURRENCY_BY_VENUE)


def test_config_venues_merge_over_the_defaults() -> None:
    settings = build_app_settings({**SAMPLE_CONFIG, "treasury_funding_currency_by_venue": {"apex": "USDC"}})

    assert settings.treasury_funding_currency_by_venue["apex"] == "USDC"
    assert settings.treasury_funding_currency_by_venue["hyperliquid"] == "USDC"


def test_a_config_can_override_a_default() -> None:
    settings = build_app_settings({**SAMPLE_CONFIG, "treasury_funding_currency_by_venue": {"edgex": "USDT"}})

    assert settings.treasury_funding_currency_by_venue["edgex"] == "USDT"
