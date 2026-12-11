"""Backtester config builder - converts raw JSON to BacktestConfig."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from backtester.domain.config import BacktestConfig, SlippageConfig, SlippageParams, StaleFilterConfig
from backtester.domain.ranking_model import build_ranking_model
from bot.application.config_builders import (
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)
from bot.domain.value_objects.symbol import Exchange, ExchangePair


_VALID_SLIPPAGE_MODELS = ("flat", "sampled", "liquidity_aware", "worst_case_spread", "book_impact")


def _build_stale_filter_config(raw: dict) -> StaleFilterConfig:
    """Parse the optional `stale_filter` block. Missing block -> defaults (enabled=True, lookback=24h,
    max_unique=2).
    """
    block = raw.get("stale_filter")
    if block is None:
        return StaleFilterConfig()
    return StaleFilterConfig(
        enabled=bool(block.get("enabled", True)),
        min_freeze_hours=int(block.get("min_freeze_hours", 3)),
        lookback_hours=int(block.get("lookback_hours", 24)),
    )


def _build_slippage_config(raw: dict) -> SlippageConfig:
    """Parse the optional `slippage` block. Missing block -> defaults (enabled=True, model=flat,
    calibrated per-exchange bps).
    """
    block = raw.get("slippage")
    if block is None:
        return SlippageConfig()
    enabled = bool(block.get("enabled", True))
    model = str(block.get("model", "flat"))
    if model not in _VALID_SLIPPAGE_MODELS:
        raise ValueError(f"slippage.model must be one of {_VALID_SLIPPAGE_MODELS}, got {model!r}")
    kwargs: dict = {"enabled": enabled, "model": model}
    bps_raw = block.get("bps_by_exchange")
    if bps_raw is not None:
        kwargs["bps_by_exchange"] = {k: Decimal(str(v)) for k, v in bps_raw.items()}
    params_raw = block.get("params_by_exchange")
    if params_raw is not None:
        kwargs["params_by_exchange"] = {
            k: SlippageParams(
                mean_bps=Decimal(str(v["mean_bps"])),
                stddev_bps=Decimal(str(v["stddev_bps"])),
            )
            for k, v in params_raw.items()
        }
    impact_raw = block.get("book_impact_factor")
    if impact_raw is not None:
        kwargs["book_impact_factor"] = Decimal(str(impact_raw))
    factor_raw = block.get("worst_case_spread_factor")
    if factor_raw is not None:
        kwargs["worst_case_spread_factor"] = Decimal(str(factor_raw))
    return SlippageConfig(**kwargs)


def _resolve_bt_min_live_spread(raw: dict) -> Decimal:
    if "min_live_spread_hourly" in raw:  # pragma: no cover - v2-key branch (legacy fallback exercised in tests)
        return Decimal(str(raw["min_live_spread_hourly"]))
    if "min_live_spread_pct" in raw:
        pct_per_8h = float(raw["min_live_spread_pct"])
        return Decimal(str(pct_per_8h / 100.0 / 8.0))
    return Decimal("0.0001")


def _tradfi_blacklist() -> frozenset[str]:
    """The venue-agnostic TradFi-perps blacklist (one shared, hot-reloadable set; see
    bot.infrastructure.exchanges.tradfi_blacklist).
    """
    from bot.infrastructure.exchanges.tradfi_blacklist import default_tradfi_blacklist

    return default_tradfi_blacklist().current()


def _quantized_funding_venues() -> frozenset[str]:
    """Venues whose funding is reported on a coarse quantized grid (lighter)."""
    from bot.infrastructure.exchanges.profiles import all_profiles

    return frozenset(name for name, p in all_profiles().items() if p.funding_quantized)


_PESSIMISTIC_BASIS_TABLES = ("slippage", "profile")


def _pessimistic_basis_table(raw: dict) -> str:
    table = str(raw.get("pessimistic_basis_table", "profile"))
    if table not in _PESSIMISTIC_BASIS_TABLES:
        raise ValueError(f"pessimistic_basis_table must be one of {_PESSIMISTIC_BASIS_TABLES}, got {table!r}")
    return table


def _load_ranking_model(raw: dict) -> dict | None:
    """`ranking_model` may be the model dict itself or a path to the JSON `scripts/trade_label_study.py
    --fit-out` wrote. A path keeps the fitted constants in one file that the study regenerates,
    rather than pasted into every config that wants them.
    """
    block = raw.get("ranking_model")
    if isinstance(block, str):
        import json
        from pathlib import Path

        loaded: dict = json.loads(Path(block).read_text())
        return loaded
    return block


def build_backtest_config(
    raw: dict,
    *,
    days: int,
    now: datetime | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    symbol_filter: frozenset[str] | None = None,
    symbol_blacklist: frozenset[str] | None = None,
    debug_symbols: frozenset[str] | None = None,
) -> BacktestConfig:
    """Build a BacktestConfig from a raw config dict + lookback days."""
    if now is None:
        now = datetime.now(tz=UTC)

    actual_end = end or now
    actual_start = start or (actual_end - timedelta(days=days))

    explicit_blacklist = symbol_blacklist or frozenset(s.upper() for s in raw.get("symbol_blacklist", []))
    effective_blacklist = explicit_blacklist | _tradfi_blacklist()

    return BacktestConfig(
        scoring=build_scoring_config(raw),
        filters=build_filter_config(raw, quantized_funding_venues=_quantized_funding_venues()),
        exit=build_exit_config(raw),
        start=actual_start,
        end=actual_end,
        initial_capital_usd=Decimal(str(raw.get("initial_capital", 2500))),
        position_size_usd=Decimal(str(raw.get("position_size_usd", 600))),
        max_positions=int(raw.get("max_positions", 4)),
        tick_interval_minutes=int(raw.get("tick_interval_minutes", 15)),
        exchange_pairs=tuple(
            ExchangePair.build_all(
                dex_exchanges=tuple(Exchange(e) for e in raw.get("trading_dex", [])),
                cex_exchanges=tuple(Exchange(e) for e in raw.get("trading_cex", [])),
                allow_cex_cex=bool(raw.get("allow_cex_cex", False)),
            )
        ),
        fee_overrides={
            **{k: Decimal(str(v)) for k, v in raw.get("dex_taker_fees", {}).items()},
            **{k: Decimal(str(v)) for k, v in raw.get("cex_taker_fees", {}).items()},
        },
        ignore_basis_pnl=raw.get("ignore_basis_pnl", False),
        min_entry_score=Decimal(str(raw.get("min_entry_score", "0.4"))),
        symbol_filter=symbol_filter or frozenset(),
        symbol_blacklist=effective_blacklist,
        debug_symbols=debug_symbols or frozenset(),
        leverage=Decimal(str(raw.get("leverage", 3))),
        enable_liquidation=True,
        phantom_liquidation_zero_surviving_leg=bool(raw.get("phantom_liquidation_zero_surviving_leg", True)),
        liquidation_hedge_break_pct=Decimal(str(raw.get("liquidation_hedge_break_pct", "0.02"))),
        # Parity params - match live bot behavior
        max_per_exchange=int(raw.get("max_per_exchange", 3)),
        cooldown_same_symbol_hours=Decimal(
            str(raw.get("cooldown_same_symbol_hours", raw.get("cooldown_same_symbol_sec", 3600) / 3600))
        ),
        min_live_spread_hourly=_resolve_bt_min_live_spread(raw),
        slippage=_build_slippage_config(raw),
        exit_fill_lag_hours=Decimal(str(raw.get("exit_fill_lag_hours", 1))),
        # Liquidity gate. Explicit `liquidity_gating_enabled` key wins;
        # otherwise mirror the live bot - gate only when the check is both
        # enabled and set to blocking.
        liquidity_gating_enabled=bool(
            raw.get(
                "liquidity_gating_enabled",
                raw.get("liquidity_check_enabled", False) and raw.get("liquidity_blocking", False),
            )
        ),
        liquidity_min_oi_multiple=float(raw.get("liquidity_min_oi_multiple", 100.0)),
        liquidity_min_depth_ratio=float(raw.get("liquidity_min_depth_ratio", 2.0)),
        liquidity_max_bid_ask_pct=float(raw.get("liquidity_max_bid_ask_pct", 0.3)),
        liquidity_long_spread_hard_cap=float(raw.get("liquidity_long_spread_hard_cap", 1.5)),
        liquidity_short_spread_hard_cap=float(raw.get("liquidity_short_spread_hard_cap", 0.5)),
        liquidity_refuse_unmeasured=bool(raw.get("liquidity_refuse_unmeasured", False)),
        pessimistic_basis_enabled=bool(raw.get("pessimistic_basis_enabled", False)),
        pessimistic_basis_bps_factor=Decimal(str(raw.get("pessimistic_basis_bps_factor", 1))),
        pessimistic_basis_table=_pessimistic_basis_table(raw),
        stale_filter=_build_stale_filter_config(raw),
        max_basis_range_24h_pct=(
            Decimal(str(raw["max_basis_range_24h_pct"])) if raw.get("max_basis_range_24h_pct") is not None else None
        ),
        max_abs_funding_accel_12h=(
            Decimal(str(raw["max_abs_funding_accel_12h"]))
            if raw.get("max_abs_funding_accel_12h") is not None
            else None
        ),
        basis_range_size_start_pct=(
            Decimal(str(raw["basis_range_size_start_pct"]))
            if raw.get("basis_range_size_start_pct") is not None
            else None
        ),
        entry_phase_max_hours=(
            Decimal(str(raw["entry_phase_max_hours"])) if raw.get("entry_phase_max_hours") is not None else None
        ),
        entry_phase_leg=str(raw.get("entry_phase_leg", "nearest")),
        ranking_model=build_ranking_model(_load_ranking_model(raw)),
        entry_phase_min_hours=(
            Decimal(str(raw["entry_phase_min_hours"])) if raw.get("entry_phase_min_hours") is not None else None
        ),
        basis_range_size_end_pct=(
            Decimal(str(raw["basis_range_size_end_pct"])) if raw.get("basis_range_size_end_pct") is not None else None
        ),
    )
