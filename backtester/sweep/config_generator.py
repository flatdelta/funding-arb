"""Sweep config generator - produces random BacktestConfig variants."""

from __future__ import annotations

import random
from datetime import datetime
from pathlib import Path

import orjson

from backtester.config import build_backtest_config
from backtester.domain.config import BacktestConfig


# Parameter ranges

ENTRY_FILTERS = [
    ("min_avg_spread_3d_apr", 80, 350, 0),
    # Upper-bound APR cap. ~500 is "essentially disabled" - almost no symbols
    # have 3d-avg APR above 500%. Lower values (150-250) cut spike-prone
    # delisting/launch funding events.
    ("max_avg_spread_3d_apr", 200, 500, 0),
    ("min_rate_stability_3d", 0.40, 0.85, 2),
    ("min_rate_history_hours", 12, 72, 0),
    ("max_entry_spread_pct", -2.0, -0.1, 1),
    ("max_spread_decay_4h", 0.3, 1.0, 2),
    ("current_vs_avg_min_ratio", 0.0, 0.40, 2),
    ("min_live_spread_pct", 0.0, 0.12, 2),
]

EXIT_THRESHOLDS = [
    ("bleeding_min_hold_hours", 6, 30, 0),
    ("max_hold_days", 3, 30, 0),
    ("min_hold_apr_24h", 20, 120, 0),
    ("inversion_grace_hours", 1, 16, 0),
    ("opp_cost_ratio", 1.0, 3.0, 1),
    # Hard stop on unrealised PnL as fraction of notional. 0.0 = disabled
    # (legacy behaviour). 0.02-0.04 catches slow-bleed positions before they
    # reach the per-leg liquidation threshold. Closer to 0 means more false
    # positives on normal volatility.
    ("hard_stop_loss_pct", 0.0, 0.05, 3),
    # rolling_funding_hours excluded: ExitPolicy.evaluate() does not implement
    # the check - swept values would be silently ignored.
]

SCORING_WEIGHTS = [
    ("w_persistence", 0.10, 0.50, 2),
    ("w_breakeven", 0.10, 0.45, 2),
    ("w_magnitude", 0.05, 0.40, 2),
    ("w_entry_penalty", 0.02, 0.20, 2),
    ("breakeven_max_hours", 16, 80, 0),
]

POSITION_SIZING = [
    ("max_positions", 2, 12, 0),
    ("min_entry_score", 0.20, 0.60, 2),
    # leverage: 1 = no leverage (liq impossible), 2-3 = moderate (liq at 33-50%
    # move), 4-5 = aggressive (liq at 20-25%).
    ("leverage", 1, 5, 0),
    # Vol-adjusted sizing on basis_range_24h. start/end in pct. Manual sweep
    # optimum (apr 30) was start=3.5/end=9.5 - we widen the range to let the
    # random search probe nearby and beyond.
    ("basis_range_size_start_pct", 2.0, 6.0, 1),
    # delta over start, then end = start + delta
    ("basis_range_size_delta_pct", 2.0, 8.0, 1),
    # Leg notional.
    ("position_size_usd", 100, 900, 0),
    # Meaningless when a single DEX anchored every pair (it equaled
    # max_positions); with the full venue set it is a real diversification knob
    # again.
    ("max_per_exchange", 2, 10, 0),
]

# The depth gate.
LIQUIDITY_GATE = [
    ("liquidity_min_depth_ratio", 2, 100, 0),
    ("liquidity_min_oi_multiple", 10, 300, 0),
    ("liquidity_max_bid_ask_pct", 0.10, 0.80, 2),
]

ALL_PARAMS = ENTRY_FILTERS + EXIT_THRESHOLDS + SCORING_WEIGHTS + POSITION_SIZING + LIQUIDITY_GATE

# Venue universe (DEX-CEX only)
_VENUE_KEEP_P = 0.75

LIVE_MIRROR_UNIVERSE = {
    "trading_dex": ["aster", "lighter", "hyperliquid"],
    "trading_cex": ["binance", "okx", "bybit", "bitget", "mexc", "gate", "kucoin", "bingx"],
}

# DEX exchanges in the codebase. Used by `config_to_json` to recover
# `trading_dex`/`trading_cex` lists from a BacktestConfig: ExchangePair.build_all
# emits BIDIRECTIONAL pairs (DEX as long AND DEX as short), so naive set-union of
# pair endpoints loses which exchange was the DEX.
_DEX_EXCHANGES: frozenset[str] = frozenset(
    {"aster", "lighter", "hyperliquid", "apex", "pacifica", "dydx", "extended", "edgex"}
)


def _sample_universe(base_raw: dict) -> dict:
    """Random venue subset of the base config's universe, one per config."""
    dex_pool = list(base_raw.get("trading_dex", []))
    cex_pool = list(base_raw.get("trading_cex", []))
    dex = [v for v in dex_pool if random.random() < _VENUE_KEEP_P]  # noqa: S311
    cex = [v for v in cex_pool if random.random() < _VENUE_KEEP_P]  # noqa: S311
    if not dex and dex_pool:
        dex = [random.choice(dex_pool)]  # noqa: S311
    if not cex and cex_pool:
        cex = [random.choice(cex_pool)]  # noqa: S311
    return {"trading_dex": dex, "trading_cex": cex}


def _sample_value(min_val: float, max_val: float, decimals: int) -> float:
    val = random.uniform(min_val, max_val)  # noqa: S311
    if decimals == 0:
        return round(val)
    return round(val, decimals)


def generate_configs(
    base_raw: dict,
    *,
    n: int = 500,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    seed: int | None = None,
) -> list[BacktestConfig]:
    """Generate n random BacktestConfig variants from a base config."""
    if seed is not None:
        random.seed(seed)

    configs: list[BacktestConfig] = []
    for _ in range(n):
        raw = dict(base_raw)
        for key, min_v, max_v, dec in ALL_PARAMS:
            raw[key] = _sample_value(min_v, max_v, dec)

        # Sizing: derive end from start + delta so that end > start always.
        delta = raw.pop("basis_range_size_delta_pct")
        raw["basis_range_size_end_pct"] = round(raw["basis_range_size_start_pct"] + delta, 1)

        # A leg notional the capital cannot carry only manufactures
        # margin-rejects; clamp size so the FULL book fits inside the margin
        # ceiling (two legs per position).
        capital = float(raw.get("initial_capital", 2500))
        margin_ceiling = float(raw.get("max_margin_ratio", 0.85))
        max_size = (capital * margin_ceiling) / (2 * raw["max_positions"])
        # floor, not round: rounding up walks the whole book past the ceiling
        # (133 * 16 = 2128 on a 2125 budget).
        raw["position_size_usd"] = int(min(raw["position_size_usd"], max_size))

        # Fixed params
        raw["w_streak"] = 0.0
        raw["rolling_funding_hours"] = 0  # ExitPolicy does not implement it

        raw.update(_sample_universe(base_raw))

        cfg = build_backtest_config(raw, days=days, start=start, end=end)
        configs.append(cfg)

    # Reference arms, always last: the base config untouched, and the
    # live-mirror universe on base knobs. Anchors for every report.
    for universe in (
        {"trading_dex": list(base_raw.get("trading_dex", [])), "trading_cex": list(base_raw.get("trading_cex", []))},
        LIVE_MIRROR_UNIVERSE,
    ):
        raw = dict(base_raw)
        raw.update(universe)
        configs.append(build_backtest_config(raw, days=days, start=start, end=end))

    return configs


def _split_dex_cex(cfg: BacktestConfig) -> tuple[list[str], list[str]]:
    """Recover (trading_dex, trading_cex) from a BacktestConfig's pair list."""
    endpoints = {ep.long_exchange.name for ep in cfg.exchange_pairs} | {
        ep.short_exchange.name for ep in cfg.exchange_pairs
    }
    dex = sorted(e for e in endpoints if e in _DEX_EXCHANGES)
    cex = sorted(e for e in endpoints if e not in _DEX_EXCHANGES)
    return dex, cex


def _exchange_label(cfg: BacktestConfig) -> str:
    dex, cex = _split_dex_cex(cfg)
    return f"{'+'.join(dex)}/{'+'.join(cex)}"


def config_to_params(cfg: BacktestConfig) -> dict[str, float | str]:
    """Extract swept parameter values from a BacktestConfig for reporting."""
    max_apr = cfg.filters.max_avg_spread_3d_apr
    return {
        "min_apr_3d": float(cfg.filters.min_avg_spread_3d_apr.as_percent),
        "max_apr_3d": float(max_apr.as_percent) if max_apr is not None else 0.0,
        "stability_3d": float(cfg.filters.min_rate_stability_3d.fraction),
        "min_history_h": float(cfg.filters.min_rate_history_hours),
        "max_entry_basis": float(cfg.filters.max_entry_spread_pct.fraction * 100),
        "decay_4h": float(cfg.filters.max_spread_decay_4h.fraction),
        "cur_vs_avg": float(cfg.filters.current_vs_avg_min_ratio),
        "min_spread_pct": float(cfg.min_live_spread_hourly * 800),
        "bleed_hold_h": float(cfg.exit.bleeding_min_hold_hours),
        "max_hold_d": float(cfg.exit.max_hold_days),
        "min_hold_apr": float(cfg.exit.min_hold_apr_24h.as_percent),
        "inv_grace_h": float(cfg.exit.inversion_grace_hours),
        "opp_cost": float(cfg.exit.opportunity_cost_ratio),
        "hard_stop_pct": float(cfg.exit.hard_stop_loss_pct.fraction),
        "w_persist": float(cfg.scoring.weights.w_persistence.fraction),
        "w_brk": float(cfg.scoring.weights.w_breakeven.fraction),
        "w_mag": float(cfg.scoring.weights.w_magnitude.fraction),
        "w_penalty": float(cfg.scoring.weights.w_entry_penalty.fraction),
        "brk_max_h": float(cfg.scoring.breakeven_max_hours),
        "max_pos": cfg.max_positions,
        "min_score": float(cfg.min_entry_score),
        "leverage": float(cfg.leverage),
        "exchanges": _exchange_label(cfg),
        "br_size_start": float(cfg.basis_range_size_start_pct) if cfg.basis_range_size_start_pct is not None else 0.0,
        "br_size_end": float(cfg.basis_range_size_end_pct) if cfg.basis_range_size_end_pct is not None else 0.0,
        "pos_size": float(cfg.position_size_usd),
        "max_per_ex": cfg.max_per_exchange,
        "liq_depth_ratio": float(cfg.liquidity_min_depth_ratio),
        "liq_oi_mult": float(cfg.liquidity_min_oi_multiple),
        "liq_ba_pct": float(cfg.liquidity_max_bid_ask_pct),
    }


def config_to_json(cfg: BacktestConfig, base_raw: dict) -> dict:
    """Build a complete JSON config from BacktestConfig for re-running."""
    p = config_to_params(cfg)
    out = dict(base_raw)

    out["min_avg_spread_3d_apr"] = p["min_apr_3d"]
    if p["max_apr_3d"]:
        out["max_avg_spread_3d_apr"] = p["max_apr_3d"]
    else:
        out.pop("max_avg_spread_3d_apr", None)
    out["min_rate_stability_3d"] = p["stability_3d"]
    out["min_rate_history_hours"] = p["min_history_h"]
    out["max_entry_spread_pct"] = p["max_entry_basis"]
    out["max_spread_decay_4h"] = p["decay_4h"]
    out["current_vs_avg_min_ratio"] = p["cur_vs_avg"]
    out["min_live_spread_pct"] = p["min_spread_pct"]
    out["bleeding_min_hold_hours"] = p["bleed_hold_h"]
    out["max_hold_days"] = p["max_hold_d"]
    out["min_hold_apr_24h"] = p["min_hold_apr"]
    out["inversion_grace_hours"] = p["inv_grace_h"]
    out["opp_cost_ratio"] = p["opp_cost"]
    out["hard_stop_loss_pct"] = p["hard_stop_pct"]
    out["rolling_funding_hours"] = 0
    out["w_persistence"] = p["w_persist"]
    out["w_breakeven"] = p["w_brk"]
    out["w_magnitude"] = p["w_mag"]
    out["w_entry_penalty"] = p["w_penalty"]
    out["w_streak"] = 0.0
    out["breakeven_max_hours"] = p["brk_max_h"]
    out["max_positions"] = p["max_pos"]
    out["min_entry_score"] = p["min_score"]
    out["leverage"] = p["leverage"]
    out["max_per_exchange"] = p["max_per_ex"]
    out["position_size_usd"] = p["pos_size"]
    out["liquidity_min_depth_ratio"] = p["liq_depth_ratio"]
    out["liquidity_min_oi_multiple"] = p["liq_oi_mult"]
    out["liquidity_max_bid_ask_pct"] = p["liq_ba_pct"]
    br_start = float(p["br_size_start"]) if isinstance(p["br_size_start"], int | float) else 0.0
    br_end = float(p["br_size_end"]) if isinstance(p["br_size_end"], int | float) else 0.0
    if br_start > 0 and br_end > br_start:
        out["basis_range_size_start_pct"] = br_start
        out["basis_range_size_end_pct"] = br_end
    else:
        out.pop("basis_range_size_start_pct", None)
        out.pop("basis_range_size_end_pct", None)

    dex, cex = _split_dex_cex(cfg)
    out["trading_dex"] = dex
    out["trading_cex"] = cex

    return out


def save_top_configs(
    results: list,
    *,
    base_raw: dict,
    top_n: int = 5,
    output_dir: str = "sweep_results_p2",
) -> list[Path]:
    """Save top N configs as ready-to-use JSON files."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Path] = []
    for i, r in enumerate(results[:top_n], 1):
        cfg_dict = config_to_json(r.config, base_raw)
        cfg_dict["_sweep_rank"] = i
        cfg_dict["_sweep_pnl"] = float(r.result.total_pnl)
        cfg_dict["_sweep_trades"] = r.result.total_trades
        cfg_dict["_sweep_win_rate"] = float(r.result.win_rate)

        path = out_dir / f"sweep_top_{i}.json"
        path.write_bytes(orjson.dumps(cfg_dict, option=orjson.OPT_INDENT_2) + b"\n")
        saved.append(path)

    return saved
