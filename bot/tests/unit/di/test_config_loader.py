"""Tests for config loader - verifies legacy JSON -> domain VO conversion."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.config.loader import (
    build_app_settings,
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)


SAMPLE_CONFIG = {
    "w_persistence": 0.3364,
    "w_breakeven": 0.3084,
    "w_magnitude": 0.2523,
    "w_entry_penalty": 0.1028,
    "w_streak": 0.0,
    "breakeven_max_hours": 38.87,
    "min_rate_history_hours": 48,
    "min_avg_spread_3d_apr": 125,
    "min_rate_stability_3d": 0.55,
    "max_entry_spread_pct": -0.5,
    "min_hold_apr_24h": 56.94,
    "inversion_grace_hours": 12,
    "opp_cost_ratio": 2.21,
    "max_hold_days": 30,
    "bleeding_min_hold_hours": 14,
    "rolling_funding_hours": 24,
    "hard_stop_loss_pct": 0,
    "trading_dex": ["aster", "lighter"],
    "trading_cex": ["okx", "binance"],
    "dry_run": True,
    "max_positions": 4,
    "max_per_exchange": 3,
    "position_size_usd": 600,
    "leverage": 3.0,
    "scan_interval_sec": 300,
    "monitor_interval_sec": 60,
}


class TestScoringConfig:
    def test_weights_are_decimal(self):
        cfg = build_scoring_config(SAMPLE_CONFIG)
        assert cfg.weights.w_persistence.fraction == Decimal("0.3364")
        assert cfg.weights.w_breakeven.fraction == Decimal("0.3084")
        assert cfg.weights.w_streak.fraction == Decimal("0")

    def test_breakeven_max_hours(self):
        cfg = build_scoring_config(SAMPLE_CONFIG)
        assert cfg.breakeven_max_hours == Decimal("38.87")


class TestFilterConfig:
    def test_min_apr_from_percent(self):
        cfg = build_filter_config(SAMPLE_CONFIG)
        # 125% APR -> fraction 1.25
        assert cfg.min_avg_spread_3d_apr.fraction == Decimal("1.25")

    def test_stability_as_ratio(self):
        cfg = build_filter_config(SAMPLE_CONFIG)
        assert cfg.min_rate_stability_3d.fraction == Decimal("0.55")


class TestExitConfig:
    def test_opportunity_cost_ratio_is_decimal(self):
        """opp_cost_ratio > 1 is legitimate - it's a multiplier, not a Ratio."""
        cfg = build_exit_config(SAMPLE_CONFIG)
        assert cfg.opportunity_cost_ratio == Decimal("2.21")

    def test_max_hold_days(self):
        cfg = build_exit_config(SAMPLE_CONFIG)
        assert cfg.max_hold_days == Decimal("30")

    def test_zero_hard_stop_loss(self):
        cfg = build_exit_config(SAMPLE_CONFIG)
        assert cfg.hard_stop_loss_pct.fraction == Decimal("0")


class TestAppSettings:
    def test_exchanges_as_exchange_vos(self):
        s = build_app_settings(SAMPLE_CONFIG)
        assert s.trading_dex == (Exchange("aster"), Exchange("lighter"))
        assert s.trading_cex == (Exchange("okx"), Exchange("binance"))

    def test_numeric_fields(self):
        s = build_app_settings(SAMPLE_CONFIG)
        assert s.position_size_usd == Decimal("600")
        assert s.leverage == Decimal("3.0")

    def test_dry_run_flag(self):
        s = build_app_settings(SAMPLE_CONFIG)
        assert s.dry_run is True

    def test_defaults_for_missing_keys(self):
        # trading_dex/cex are required by validation; all other keys use defaults
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"]})
        assert s.dry_run is True
        assert s.max_positions == 4
        assert s.max_per_exchange == 3
        assert s.cooldown_same_symbol_sec == 3600
        assert s.min_entry_score == Decimal("0.4")

    def test_halt_file_path_reads_env_when_config_is_silent(self, monkeypatch):
        """FUNDING_ARB_HALT_FILE was documented for months and never read: the live halt file sat at
        /app/halt inside the container, where neither the operator's `touch` nor the exposure
        guardian could reach it.
        """
        monkeypatch.setenv("FUNDING_ARB_HALT_FILE", "/app/data_ccxt/halt_live")
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"]})
        assert s.halt_file_path == "/app/data_ccxt/halt_live"

    def test_halt_file_path_config_key_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("FUNDING_ARB_HALT_FILE", "/app/data_ccxt/halt_live")
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"], "halt_file_path": "state/halt"})
        assert s.halt_file_path == "state/halt"

    def test_halt_file_path_falls_back_to_cwd_relative(self, monkeypatch):
        monkeypatch.delenv("FUNDING_ARB_HALT_FILE", raising=False)
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"]})
        assert s.halt_file_path == "halt"

    def test_min_entry_score_from_config(self):
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "min_entry_score": 0.46,
            }
        )
        assert s.min_entry_score == Decimal("0.46")

    def test_min_live_spread_legacy_key(self):
        """Legacy min_live_spread_pct (% per 8h) is converted to hourly fraction."""
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "min_live_spread_pct": 0.06,
            }
        )
        # 0.06% / 100 / 8 = 0.000075
        assert s.min_live_spread_hourly == Decimal("0.000075")

    def test_min_live_spread_v2_key_takes_precedence(self):
        """If both keys present, v2 key wins."""
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "min_live_spread_hourly": "0.0001",
                "min_live_spread_pct": 0.06,
            }
        )
        assert s.min_live_spread_hourly == Decimal("0.0001")

    def test_current_vs_avg_min_ratio_loaded(self):
        cfg = build_filter_config({"current_vs_avg_min_ratio": 0.25})
        assert cfg.current_vs_avg_min_ratio == Decimal("0.25")

    def test_current_vs_avg_min_ratio_default_disabled(self):
        cfg = build_filter_config({})
        assert cfg.current_vs_avg_min_ratio == Decimal("0")

    def test_max_basis_deterioration_pct_default(self):
        # Default is 0.003 (0.3%) when the key is absent.
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"]})
        assert s.max_basis_deterioration_pct == Decimal("0.003")

    def test_max_basis_deterioration_pct_loaded_from_config(self):
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "max_basis_deterioration_pct": 0.005,
            }
        )
        assert s.max_basis_deterioration_pct == Decimal("0.005")

    def test_max_basis_deterioration_pct_zero_disables(self):
        # 0 is the documented "disable" sentinel; the loader must preserve it.
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "max_basis_deterioration_pct": 0,
            }
        )
        assert s.max_basis_deterioration_pct == Decimal("0")


class TestLiquiditySettings:
    """Loader maps liquidity_max_{long,short}_spread_pct from config JSON."""

    def _base(self) -> dict:
        return {"trading_dex": ["aster"], "trading_cex": ["okx"]}

    def test_per_leg_defaults_to_none_when_keys_absent(self):
        s = build_app_settings(self._base())
        assert s.liquidity_max_long_spread_pct is None
        assert s.liquidity_max_short_spread_pct is None

    def test_per_leg_loaded_when_present(self):
        cfg = self._base() | {
            "liquidity_max_long_spread_pct": 0.0,
            "liquidity_max_short_spread_pct": 0.5,
        }
        s = build_app_settings(cfg)
        assert s.liquidity_max_long_spread_pct == 0.0
        assert s.liquidity_max_short_spread_pct == 0.5

    def test_per_leg_independent(self):
        # Only one of the two keys present - the other stays None.
        cfg = self._base() | {"liquidity_max_short_spread_pct": 0.75}
        s = build_app_settings(cfg)
        assert s.liquidity_max_long_spread_pct is None
        assert s.liquidity_max_short_spread_pct == 0.75

    def test_legacy_max_bid_ask_pct_unaffected(self):
        # Adding the new keys must not change the legacy field.
        cfg = self._base() | {
            "liquidity_max_bid_ask_pct": 0.2,
            "liquidity_max_short_spread_pct": 0.5,
        }
        s = build_app_settings(cfg)
        assert s.liquidity_max_bid_ask_pct == 0.2
        assert s.liquidity_max_short_spread_pct == 0.5

    def test_hard_cap_defaults_when_keys_absent(self):
        s = build_app_settings(self._base())
        assert s.liquidity_long_spread_hard_cap == 1.5
        assert s.liquidity_short_spread_hard_cap == 0.5

    def test_hard_caps_loaded_when_present(self):
        cfg = self._base() | {
            "liquidity_long_spread_hard_cap": 2.0,
            "liquidity_short_spread_hard_cap": 0.3,
        }
        s = build_app_settings(cfg)
        assert s.liquidity_long_spread_hard_cap == 2.0
        assert s.liquidity_short_spread_hard_cap == 0.3

    def test_hard_caps_can_be_disabled_via_zero(self):
        # 0.0 means "no hard cap" (mirrors the max_*_spread_pct=0 convention).
        cfg = self._base() | {
            "liquidity_long_spread_hard_cap": 0.0,
            "liquidity_short_spread_hard_cap": 0.0,
        }
        s = build_app_settings(cfg)
        assert s.liquidity_long_spread_hard_cap == 0.0
        assert s.liquidity_short_spread_hard_cap == 0.0


class TestMarginModelSettings:
    def test_defaults_to_the_cross_model(self):
        s = build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"]})
        assert s.margin_model == "cross"
        assert s.maintenance_margin_rate == Decimal("0.02")

    def test_isolated_is_the_documented_revert(self):
        s = build_app_settings(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["okx"],
                "margin_model": " Isolated ",
                "maintenance_margin_rate": 0.005,
            }
        )
        assert s.margin_model == "isolated"
        assert s.maintenance_margin_rate == Decimal("0.005")

    def test_unknown_model_is_refused(self):
        with pytest.raises(ValueError, match="margin_model"):
            build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"], "margin_model": "hybrid"})

    def test_maintenance_rate_must_be_a_fraction(self):
        with pytest.raises(ValueError, match="maintenance_margin_rate"):
            build_app_settings({"trading_dex": ["aster"], "trading_cex": ["okx"], "maintenance_margin_rate": 1.5})


class TestEntryPriceCapSettings:
    """Price-capped IOC entry legs - off by default, per-venue overrides."""

    @staticmethod
    def _cfg(**extra) -> dict:
        return {"trading_dex": ["aster"], "trading_cex": ["okx"], **extra}

    def test_defaults(self) -> None:
        s = build_app_settings(self._cfg())
        assert s.entry_price_cap_enabled is False
        assert s.entry_price_cap_bps == {}
        assert s.entry_price_cap_min_bps == Decimal("25")
        assert s.entry_price_cap_half_spread_multiple == Decimal("3")

    def test_loaded_from_config(self) -> None:
        s = build_app_settings(
            self._cfg(
                entry_price_cap_enabled=True,
                entry_price_cap_bps={"Aster": 40, "lighter": "80"},
                entry_price_cap_min_bps=20,
                entry_price_cap_half_spread_multiple=2.5,
            )
        )
        assert s.entry_price_cap_enabled is True
        assert s.entry_price_cap_bps == {"aster": Decimal("40"), "lighter": Decimal("80")}
        assert s.entry_price_cap_min_bps == Decimal("20")
        assert s.entry_price_cap_half_spread_multiple == Decimal("2.5")

    def test_null_override_map_is_empty(self) -> None:
        s = build_app_settings(self._cfg(entry_price_cap_bps=None))
        assert s.entry_price_cap_bps == {}
