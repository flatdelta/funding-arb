"""Tests for the sweep config generator."""

from __future__ import annotations

from decimal import Decimal

from backtester.sweep.config_generator import (
    ALL_PARAMS,
    LIVE_MIRROR_UNIVERSE,
    config_to_params,
    generate_configs,
)


_BASE_RAW = {
    "trading_dex": ["aster"],
    "trading_cex": ["okx", "binance"],
    "dex_taker_fees": {"aster": 0.00045},
    "cex_taker_fees": {"okx": 0.0005, "binance": 0.0004},
}

# `generate_configs` appends two fixed arms after the sampled ones: the base
# config untouched, and the live-mirror universe.
_REFERENCE_ARMS = 2

# Swept-parameter name -> the key `config_to_params` reports it under.
_REPORTED_AS = {
    "min_avg_spread_3d_apr": "min_apr_3d",
    "max_avg_spread_3d_apr": "max_apr_3d",
    "min_rate_stability_3d": "stability_3d",
    "min_rate_history_hours": "min_history_h",
    "max_entry_spread_pct": "max_entry_basis",
    "max_spread_decay_4h": "decay_4h",
    "current_vs_avg_min_ratio": "cur_vs_avg",
    "min_live_spread_pct": "min_spread_pct",
    "bleeding_min_hold_hours": "bleed_hold_h",
    "max_hold_days": "max_hold_d",
    "min_hold_apr_24h": "min_hold_apr",
    "inversion_grace_hours": "inv_grace_h",
    "opp_cost_ratio": "opp_cost",
    "hard_stop_loss_pct": "hard_stop_pct",
    "w_persistence": "w_persist",
    "w_breakeven": "w_brk",
    "w_magnitude": "w_mag",
    "w_entry_penalty": "w_penalty",
    "breakeven_max_hours": "brk_max_h",
    "max_positions": "max_pos",
    "min_entry_score": "min_score",
    "leverage": "leverage",
    "basis_range_size_start_pct": "br_size_start",
    # end = start + delta, so the delta's own range is checked on the
    # difference rather than on a reported key of its own.
    "basis_range_size_delta_pct": "br_size_end",
    "position_size_usd": "pos_size",
    "max_per_exchange": "max_per_ex",
    "liquidity_min_depth_ratio": "liq_depth_ratio",
    "liquidity_min_oi_multiple": "liq_oi_mult",
    "liquidity_max_bid_ask_pct": "liq_ba_pct",
}

# Two reported values are not the sampled value itself, and are checked by
# their own tests below instead of against the declared range.
_DERIVED = {
    "basis_range_size_delta_pct",  # reported as start + delta
    "position_size_usd",  # clamped to what the capital can carry
}

# Base config defaults, used by the reference arms (`initial_capital` and
# `max_margin_ratio` are absent from `_BASE_RAW`, so the generator's own
# fallbacks apply).
_CAPITAL = 2500.0
_MARGIN_CEILING = 0.85


def _sampled(configs: list, n: int) -> list:
    """The random arms only - the two reference arms carry base values, which are under no obligation
    to sit inside the sampled ranges.
    """
    return configs[:n]


class TestGenerateConfigs:
    def test_generates_requested_count_plus_the_reference_arms(self):
        configs = generate_configs(_BASE_RAW, n=10, days=7)
        assert len(configs) == 10 + _REFERENCE_ARMS

    def test_reference_arms_are_the_base_and_the_live_mirror_universes(self):
        configs = generate_configs(_BASE_RAW, n=3, days=7, seed=11)
        base_arm, live_arm = configs[-2], configs[-1]

        base_venues = {p.long_exchange.name for p in base_arm.exchange_pairs} | {
            p.short_exchange.name for p in base_arm.exchange_pairs
        }
        live_venues = {p.long_exchange.name for p in live_arm.exchange_pairs} | {
            p.short_exchange.name for p in live_arm.exchange_pairs
        }

        assert base_venues == {"aster", "okx", "binance"}
        assert live_venues == set(LIVE_MIRROR_UNIVERSE["trading_dex"]) | set(LIVE_MIRROR_UNIVERSE["trading_cex"])

    def test_all_configs_are_valid(self):
        configs = generate_configs(_BASE_RAW, n=50, days=7, seed=123)
        for cfg in configs:
            assert cfg.max_positions >= 2
            assert cfg.min_entry_score >= Decimal("0.20")
            assert cfg.filters.min_avg_spread_3d_apr.fraction > 0
            assert cfg.filters.min_rate_stability_3d.fraction > 0
            assert cfg.exit.max_hold_days > 0
            assert cfg.exit.bleeding_min_hold_hours > 0
            assert 1 <= int(cfg.leverage) <= 5
            assert cfg.enable_liquidation is True
            assert cfg.max_per_exchange >= 2

    def test_seed_produces_deterministic_output(self):
        a = generate_configs(_BASE_RAW, n=5, days=7, seed=42)
        b = generate_configs(_BASE_RAW, n=5, days=7, seed=42)
        for ca, cb in zip(a, b, strict=True):
            assert ca.min_entry_score == cb.min_entry_score
            assert ca.max_positions == cb.max_positions
            assert ca.leverage == cb.leverage

    def test_different_seeds_produce_different_output(self):
        a = generate_configs(_BASE_RAW, n=5, days=7, seed=1)
        b = generate_configs(_BASE_RAW, n=5, days=7, seed=2)
        scores_a = [c.min_entry_score for c in a]
        scores_b = [c.min_entry_score for c in b]
        assert scores_a != scores_b

    def test_sampled_parameters_stay_inside_their_declared_ranges(self):
        """Bounds come from ALL_PARAMS, so a widened range cannot leave a stale assertion behind -
        which is how `max_pos` reached 12 against a test still demanding 10.
        """
        n = 100
        configs = generate_configs(_BASE_RAW, n=n, days=7, seed=99)
        for cfg in _sampled(configs, n):
            p = config_to_params(cfg)
            for name, min_v, max_v, _dec in ALL_PARAMS:
                if name in _DERIVED:
                    continue
                value = float(p[_REPORTED_AS[name]])
                assert min_v <= value <= max_v, f"{name}={value} outside [{min_v}, {max_v}]"

    def test_the_basis_range_delta_stays_inside_its_declared_range(self):
        n = 50
        configs = generate_configs(_BASE_RAW, n=n, days=7, seed=7)
        (_, min_delta, max_delta, _dec) = next(p for p in ALL_PARAMS if p[0] == "basis_range_size_delta_pct")
        for cfg in _sampled(configs, n):
            p = config_to_params(cfg)
            delta = float(p["br_size_end"]) - float(p["br_size_start"])
            # start and end are rounded to one decimal independently.
            assert min_delta - 0.05 <= delta <= max_delta + 0.05

    def test_position_size_is_clamped_to_what_the_capital_can_carry(self):
        """The full book, both legs, must fit under the margin ceiling - the clamp floors rather than
        rounds, because rounding up walks the book past it (133 * 16 = 2128 on a 2125 budget).
        """
        n = 100
        configs = generate_configs(_BASE_RAW, n=n, days=7, seed=5)
        for cfg in _sampled(configs, n):
            p = config_to_params(cfg)
            book = float(p["pos_size"]) * 2 * int(p["max_pos"])
            assert 0 < float(p["pos_size"]) <= 900
            assert book <= _CAPITAL * _MARGIN_CEILING

    def test_sampled_universe_stays_inside_the_base_universe(self):
        n = 50
        configs = generate_configs(_BASE_RAW, n=n, days=7, seed=55)
        allowed = set(_BASE_RAW["trading_dex"]) | set(_BASE_RAW["trading_cex"])
        for cfg in _sampled(configs, n):
            venues = {p.long_exchange.name for p in cfg.exchange_pairs} | {
                p.short_exchange.name for p in cfg.exchange_pairs
            }
            assert venues <= allowed
            assert "aster" in venues, "the only DEX in the base universe must anchor every pair"

    def test_exchange_cex_combos_vary(self):
        """With enough configs, we should see different CEX combos."""
        configs = generate_configs(_BASE_RAW, n=50, days=7, seed=55)
        labels = {config_to_params(c)["exchanges"] for c in configs}
        assert len(labels) > 1

    def test_rolling_funding_always_zero(self):
        configs = generate_configs(_BASE_RAW, n=20, days=7, seed=77)
        for cfg in configs:
            assert cfg.exit.rolling_funding_hours == 0

    def test_leverage_varies(self):
        """Leverage should vary across configs."""
        configs = generate_configs(_BASE_RAW, n=50, days=7, seed=88)
        leverages = {int(c.leverage) for c in configs}
        assert len(leverages) > 1


class TestConfigToParams:
    def test_every_swept_parameter_is_reported(self):
        """The mapping is total in both directions: a knob the sweep samples but does not report is a
        knob the JSON round-trip freezes.
        """
        assert {name for name, *_ in ALL_PARAMS} == set(_REPORTED_AS)

    def test_extracts_all_keys(self):
        configs = generate_configs(_BASE_RAW, n=1, days=7, seed=1)
        p = config_to_params(configs[0])
        assert set(p) == set(_REPORTED_AS.values()) | {"exchanges"}

    def test_all_values_are_numeric_or_string(self):
        configs = generate_configs(_BASE_RAW, n=1, days=7, seed=1)
        p = config_to_params(configs[0])
        for key, val in p.items():
            assert isinstance(val, (int, float, str)), f"{key} is {type(val)}"

    def test_exchanges_label_has_aster(self):
        configs = generate_configs(_BASE_RAW, n=1, days=7, seed=1)
        label = config_to_params(configs[0])["exchanges"]
        assert "aster" in str(label)
