"""Tests for resolve_trading_mode in infrastructure.config.loader."""

from __future__ import annotations

import pytest

from bot.application.trading_mode import TradingMode
from bot.infrastructure.config.loader import resolve_trading_mode


class TestResolveTradingMode:
    def test_explicit_trading_mode_takes_priority(self) -> None:
        # Even if legacy dry_run present, explicit trading_mode wins
        assert resolve_trading_mode({"trading_mode": "live", "dry_run": True}) is TradingMode.LIVE
        assert resolve_trading_mode({"trading_mode": "testnet"}) is TradingMode.TESTNET
        assert resolve_trading_mode({"trading_mode": "dry_run"}) is TradingMode.DRY_RUN

    def test_accepts_aliases(self) -> None:
        assert resolve_trading_mode({"trading_mode": "prod"}) is TradingMode.LIVE
        assert resolve_trading_mode({"trading_mode": "demo"}) is TradingMode.TESTNET
        assert resolve_trading_mode({"trading_mode": "shadow"}) is TradingMode.DRY_RUN

    def test_legacy_dry_run_true_maps_to_dry_run(self) -> None:
        assert resolve_trading_mode({"dry_run": True}) is TradingMode.DRY_RUN

    def test_legacy_dry_run_false_maps_to_live(self) -> None:
        # No trading_mode key, only legacy dry_run=False -> assume LIVE
        assert resolve_trading_mode({"dry_run": False}) is TradingMode.LIVE

    def test_empty_config_defaults_to_dry_run(self) -> None:
        assert resolve_trading_mode({}) is TradingMode.DRY_RUN

    def test_unknown_trading_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown trading_mode"):
            resolve_trading_mode({"trading_mode": "mainnet"})
