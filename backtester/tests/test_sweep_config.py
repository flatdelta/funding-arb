"""Tests for sweep config serialization (config_to_json round-trip)."""

from __future__ import annotations

import orjson

from backtester.config import build_backtest_config
from backtester.sweep.config_generator import (
    _DEX_EXCHANGES,
    _split_dex_cex,
    config_to_json,
)


def _base_raw() -> dict:
    return {
        "trading_mode": "live",
        "dry_run": False,
        "trading_dex": ["aster"],
        "trading_cex": ["binance", "okx"],
        "max_positions": 4,
        "max_per_exchange": 10,
        "cooldown_same_symbol_sec": 3600,
        "position_size_usd": 500,
        "leverage": 4.0,
        "initial_capital": 2500,
        "max_margin_ratio": 0.85,
        "scan_interval_sec": 300,
        "monitor_interval_sec": 60,
        "min_entry_score": 0.4,
        "min_live_spread_pct": 0.05,
        "min_avg_spread_3d_apr": 100.0,
        "min_rate_stability_3d": 0.5,
        "min_rate_history_hours": 14.0,
        "max_entry_spread_pct": -1.5,
        "max_spread_decay_4h": 0.7,
        "current_vs_avg_min_ratio": 0.25,
        "w_persistence": 0.3,
        "w_breakeven": 0.4,
        "w_magnitude": 0.2,
        "w_entry_penalty": 0.1,
        "w_streak": 0.0,
        "breakeven_max_hours": 48.0,
        "min_hold_apr_24h": 30.0,
        "inversion_grace_hours": 1.0,
        "opp_cost_ratio": 1.5,
        "max_hold_days": 7.0,
        "hard_stop_loss_pct": 0,
        "bleeding_min_hold_hours": 10.0,
        "rolling_funding_hours": 0,
        "data": {
            "prices_path": "data_ccxt/market/prices_hourly",
            "funding_rates_path": "data_ccxt/market/funding_rates",
        },
    }


class TestSplitDexCex:
    """`_split_dex_cex` recovers original lists from a bidirectional pair set."""

    def test_aster_binance_okx_combo(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = ["binance", "okx"]
        cfg = build_backtest_config(raw, days=1)

        dex, cex = _split_dex_cex(cfg)
        assert dex == ["aster"]
        assert cex == ["binance", "okx"]

    def test_aster_binance_only(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = ["binance"]
        cfg = build_backtest_config(raw, days=1)

        dex, cex = _split_dex_cex(cfg)
        assert dex == ["aster"]
        assert cex == ["binance"]

    def test_aster_okx_only(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = ["okx"]
        cfg = build_backtest_config(raw, days=1)

        dex, cex = _split_dex_cex(cfg)
        assert dex == ["aster"]
        assert cex == ["okx"]


class TestTradfiBlacklist:
    """build_backtest_config applies the venue-agnostic TradFi blacklist (one shared, hot-reloadable
    set) so the backtester rejects the same equity/RWA perps the live bot does.
    """

    def test_config_blacklists_equity_perps(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["lighter"]
        raw["trading_cex"] = ["binance"]
        cfg = build_backtest_config(raw, days=1)
        for sym in ("COINUSDT", "HOODUSDT", "XPDUSDT", "NVDAUSDT"):
            assert sym in cfg.symbol_blacklist
        assert "BTCUSDT" not in cfg.symbol_blacklist

    def test_blacklist_is_venue_agnostic(self) -> None:
        # The TradFi set is now global policy, not per-venue: even a config
        # whose venues don't list a given tradfi symbol still blacklists it
        # (harmless - the symbol isn't in those venues' universes anyway).
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = []
        cfg = build_backtest_config(raw, days=1)
        assert "COINUSDT" in cfg.symbol_blacklist
        assert "BTCUSDT" not in cfg.symbol_blacklist

    def test_explicit_blacklist_unions_with_tradfi(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["lighter"]
        raw["trading_cex"] = ["binance"]
        cfg = build_backtest_config(raw, days=1, symbol_blacklist=frozenset({"DAMUSDT"}))
        assert "DAMUSDT" in cfg.symbol_blacklist  # explicit (CLI / config)
        assert "COINUSDT" in cfg.symbol_blacklist  # tradfi (profile)


class TestExitFillLag:
    """`exit_fill_lag_hours` defaults to 1 (look-ahead fixed) and is overridable from the raw config."""

    def test_defaults_to_one_hour(self) -> None:
        cfg = build_backtest_config(_base_raw(), days=1)
        from decimal import Decimal

        assert cfg.exit_fill_lag_hours == Decimal("1")

    def test_raw_override_respected(self) -> None:
        from decimal import Decimal

        raw = _base_raw()
        raw["exit_fill_lag_hours"] = 0
        cfg = build_backtest_config(raw, days=1)
        assert cfg.exit_fill_lag_hours == Decimal("0")


class TestLiquidityGatingConfig:
    def test_defaults_off(self) -> None:
        cfg = build_backtest_config(_base_raw(), days=1)
        assert cfg.liquidity_gating_enabled is False

    def test_explicit_enable(self) -> None:
        raw = _base_raw()
        raw["liquidity_gating_enabled"] = True
        cfg = build_backtest_config(raw, days=1)
        assert cfg.liquidity_gating_enabled is True

    def test_fallback_requires_enabled_and_blocking(self) -> None:
        raw = _base_raw()
        raw["liquidity_check_enabled"] = True
        raw["liquidity_blocking"] = True
        assert build_backtest_config(raw, days=1).liquidity_gating_enabled is True
        # observe-only (enabled but not blocking) -> gate stays off
        raw["liquidity_blocking"] = False
        assert build_backtest_config(raw, days=1).liquidity_gating_enabled is False

    def test_thresholds_read_from_raw(self) -> None:
        raw = _base_raw()
        raw["liquidity_min_oi_multiple"] = 50
        raw["liquidity_min_depth_ratio"] = 1.5
        raw["liquidity_max_bid_ask_pct"] = 0.25
        cfg = build_backtest_config(raw, days=1)
        assert cfg.liquidity_min_oi_multiple == 50.0
        assert cfg.liquidity_min_depth_ratio == 1.5
        assert cfg.liquidity_max_bid_ask_pct == 0.25

    def test_thresholds_default_to_production_values(self) -> None:
        cfg = build_backtest_config(_base_raw(), days=1)
        assert cfg.liquidity_min_oi_multiple == 100.0
        assert cfg.liquidity_min_depth_ratio == 2.0
        assert cfg.liquidity_max_bid_ask_pct == 0.3


class TestConfigToJsonRoundTrip:
    """Saved sweep configs must round-trip back into a buildable BacktestConfig."""

    def test_round_trip_aster_binance_okx(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = ["binance", "okx"]
        cfg = build_backtest_config(raw, days=1)

        out = config_to_json(cfg, raw)

        assert out["trading_dex"] == ["aster"]
        assert sorted(out["trading_cex"]) == ["binance", "okx"]
        # Critical: dex and cex must not overlap.
        assert not (set(out["trading_dex"]) & set(out["trading_cex"]))

        # Saved JSON must be re-buildable.
        cfg_round = build_backtest_config(out, days=1)
        original_pairs = {(p.long_exchange.name, p.short_exchange.name) for p in cfg.exchange_pairs}
        round_pairs = {(p.long_exchange.name, p.short_exchange.name) for p in cfg_round.exchange_pairs}
        assert original_pairs == round_pairs

    def test_round_trip_aster_binance_only(self) -> None:
        raw = _base_raw()
        raw["trading_dex"] = ["aster"]
        raw["trading_cex"] = ["binance"]
        cfg = build_backtest_config(raw, days=1)

        out = config_to_json(cfg, raw)
        assert out["trading_dex"] == ["aster"]
        assert out["trading_cex"] == ["binance"]
        # Re-build to confirm.
        build_backtest_config(out, days=1)

    def test_serialized_json_loads(self) -> None:
        """Serialize -> JSON string -> parse -> re-build, end-to-end."""
        raw = _base_raw()
        cfg = build_backtest_config(raw, days=1)

        out = config_to_json(cfg, raw)
        text = orjson.dumps(out)
        reparsed = orjson.loads(text)

        # Must succeed without ExchangeMismatchError.
        build_backtest_config(reparsed, days=1)


class TestKnownDexExchanges:
    """Sanity: `_DEX_EXCHANGES` contains the expected DEX names."""

    def test_aster_is_dex(self) -> None:
        assert "aster" in _DEX_EXCHANGES

    def test_lighter_is_dex(self) -> None:
        assert "lighter" in _DEX_EXCHANGES

    def test_binance_is_not_dex(self) -> None:
        assert "binance" not in _DEX_EXCHANGES

    def test_okx_is_not_dex(self) -> None:
        assert "okx" not in _DEX_EXCHANGES


class TestUniverseSampling:
    @staticmethod
    def _wide_raw() -> dict:
        raw = _base_raw()
        raw["trading_dex"] = ["aster", "lighter", "hyperliquid", "apex"]
        raw["trading_cex"] = ["binance", "okx", "bybit", "gate", "htx"]
        return raw

    def test_every_listed_venue_is_reachable(self) -> None:
        from backtester.sweep.config_generator import generate_configs

        raw = self._wide_raw()
        cfgs = generate_configs(raw, n=60, days=1, seed=7)
        seen: set[str] = set()
        for cfg in cfgs[:-2]:  # sampled arms only: the live-mirror reference
            for pair in cfg.exchange_pairs:  # arm carries venues outside this
                seen.add(pair.long_exchange.name)  # test's little universe
                seen.add(pair.short_exchange.name)
        assert seen == set(raw["trading_dex"]) | set(raw["trading_cex"])

    def test_universes_actually_vary(self) -> None:
        from backtester.sweep.config_generator import _split_dex_cex, generate_configs

        cfgs = generate_configs(self._wide_raw(), n=40, days=1, seed=7)
        universes = {tuple(sorted(d) + sorted(c)) for d, c in map(_split_dex_cex, cfgs[:-2])}
        assert len(universes) > 5, "membership is a swept dimension, not a constant"

    def test_reference_arms_are_appended_last(self) -> None:
        from backtester.sweep.config_generator import (
            LIVE_MIRROR_UNIVERSE,
            _split_dex_cex,
            generate_configs,
        )

        raw = self._wide_raw()
        cfgs = generate_configs(raw, n=5, days=1, seed=7)
        assert len(cfgs) == 7, "n random + 2 reference arms"
        base_dex, base_cex = _split_dex_cex(cfgs[-2])
        assert (sorted(base_dex), sorted(base_cex)) == (sorted(raw["trading_dex"]), sorted(raw["trading_cex"]))
        live_dex, live_cex = _split_dex_cex(cfgs[-1])
        assert sorted(live_dex) == sorted(LIVE_MIRROR_UNIVERSE["trading_dex"])
        assert sorted(live_cex) == sorted(LIVE_MIRROR_UNIVERSE["trading_cex"])

    def test_position_size_respects_the_margin_ceiling(self) -> None:
        from backtester.sweep.config_generator import generate_configs

        # Sampled arms only: the reference arms mirror real configs verbatim
        # and take no clamp.
        for cfg in generate_configs(self._wide_raw(), n=40, days=1, seed=11)[:-2]:
            book = float(cfg.position_size_usd) * 2 * cfg.max_positions
            assert book <= float(cfg.initial_capital_usd) * 0.85

    def test_liquidity_gate_knobs_are_swept(self) -> None:
        from backtester.sweep.config_generator import generate_configs

        cfgs = generate_configs(self._wide_raw(), n=30, days=1, seed=3)
        ratios = {cfg.liquidity_min_depth_ratio for cfg in cfgs[:-2]}
        assert len(ratios) > 10, "a mandatory knob has to vary across the sweep"


class TestWidenedDexClassification:
    def test_every_onboarded_dex_classifies_as_dex(self) -> None:
        for venue in ("hyperliquid", "apex", "pacifica", "dydx", "extended", "edgex"):
            assert venue in _DEX_EXCHANGES, venue

    def test_backpack_stays_cex_side(self) -> None:
        # Matches the daemon/dry classification: backpack rides trading_cex.
        assert "backpack" not in _DEX_EXCHANGES


class TestRoundTripKeepsTheNewKnobs:
    """A knob that is sampled but not serialized is silently un-swept by every JSON round-trip."""

    def test_all_widened_knobs_survive_config_to_json(self) -> None:
        from backtester.config import build_backtest_config
        from backtester.sweep.config_generator import config_to_json, generate_configs

        raw = _base_raw()
        raw["trading_dex"] = ["aster", "lighter"]
        raw["trading_cex"] = ["binance", "okx", "gate"]
        for cfg in generate_configs(raw, n=8, days=1, seed=13)[:-2]:
            rebuilt = build_backtest_config(config_to_json(cfg, raw), days=1)
            for attr in (
                "position_size_usd",
                "max_per_exchange",
                "liquidity_min_depth_ratio",
                "liquidity_min_oi_multiple",
                "liquidity_max_bid_ask_pct",
            ):
                assert float(getattr(cfg, attr)) == float(getattr(rebuilt, attr)), attr
