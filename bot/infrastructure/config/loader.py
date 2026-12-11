"""Reads a JSON config file and produces strongly-typed domain configuration VOs. This is the only
place where raw JSON floats are converted to Decimal - downstream code never touches raw config.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import orjson

from bot.application.config_builders import (
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)
from bot.application.services.funding_economics import DEFAULT_LANE_COSTS_USD
from bot.application.settings import (
    DEFAULT_FUNDING_CURRENCY_BY_VENUE,
    AppSettings,
    DatabaseSettings,
    DataSettings,
    TelegramSettings,
)
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.safety.file_halt_switch import default_halt_path


__all__ = [
    "AppSettings",
    "DataSettings",
    "DatabaseSettings",
    "TelegramSettings",
    "build_app_settings",
    "build_exit_config",
    "build_filter_config",
    "build_scoring_config",
    "load_config",
    "resolve_trading_mode",
]


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def load_config(path: str | Path) -> dict:  # pragma: no cover - thin orjson wrapper, exercised by integration
    return dict(orjson.loads(Path(path).read_bytes()))


def _resolve_min_live_spread(cfg: dict) -> Decimal:
    """Resolve min_live_spread_hourly from config."""
    if "min_live_spread_hourly" in cfg:
        return _d(cfg["min_live_spread_hourly"])
    if "min_live_spread_pct" in cfg:
        pct_per_8h = float(cfg["min_live_spread_pct"])
        return _d(pct_per_8h / 100.0 / 8.0)
    return _d("0.00001")


def resolve_trading_mode(cfg: dict) -> TradingMode:
    """Resolve trading_mode from config."""
    if "trading_mode" in cfg:
        return TradingMode.from_str(str(cfg["trading_mode"]))
    if "dry_run" in cfg:
        return TradingMode.DRY_RUN if bool(cfg["dry_run"]) else TradingMode.LIVE
    return TradingMode.DRY_RUN


def build_app_settings(cfg: dict) -> AppSettings:
    import os

    tg_token = cfg.get("telegram_bot_token", "") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_chat = cfg.get("telegram_chat_id", "") or os.environ.get("TELEGRAM_CHAT_ID", "")

    trading_mode = resolve_trading_mode(cfg)
    # Keep legacy `dry_run` coherent with trading_mode; AppSettings asserts this.
    dry_run = trading_mode is TradingMode.DRY_RUN

    return AppSettings(
        dry_run=dry_run,
        trading_mode=trading_mode,
        max_positions=int(cfg.get("max_positions", 4)),
        max_per_exchange=int(cfg.get("max_per_exchange", 3)),
        cooldown_same_symbol_sec=int(cfg.get("cooldown_same_symbol_sec", 3600)),
        position_size_usd=_d(cfg.get("position_size_usd", 600)),
        leverage=_d(cfg.get("leverage", 3)),
        scan_interval_sec=int(cfg.get("scan_interval_sec", 300)),
        monitor_interval_sec=int(cfg.get("monitor_interval_sec", 60)),
        trading_dex=tuple(Exchange(e) for e in cfg.get("trading_dex", [])),
        trading_cex=tuple(Exchange(e) for e in cfg.get("trading_cex", [])),
        allow_cex_cex=bool(cfg.get("allow_cex_cex", False)),
        mirror_live_dsn=cfg.get("mirror_live_dsn") or None,
        log_file=cfg.get("log_file", "logs/bot.log"),
        excluded_dex_for_scan=tuple(Exchange(e) for e in cfg.get("excluded_dex_for_scan", [])),
        min_live_spread_hourly=_resolve_min_live_spread(cfg),
        min_entry_score=_d(cfg.get("min_entry_score", 0.4)),
        min_expected_net_usd=_d(cfg.get("min_expected_net_usd", 0)),
        telegram=TelegramSettings(bot_token=tg_token, chat_id=str(tg_chat)),
        data=DataSettings(
            funding_rates_path=cfg.get("funding_rates_path", "data_ccxt/market/funding_rates"),
            prices_path=cfg.get("prices_path", "data_ccxt/market/prices_hourly"),
            liquidity_path=cfg.get("liquidity_path", "data_ccxt/market/liquidity"),
        ),
        database=DatabaseSettings(
            state_db_url=os.environ.get(
                "DATABASE_URL",
                cfg.get(
                    "state_db_url",
                    "postgresql+psycopg://funding_bot:funding_bot@localhost:5432/funding_bot",  # pragma: allowlist secret
                ),
            ),
        ),
        # Liquidity settings (FIX: were not wired from config)
        liquidity_check_enabled=cfg.get("liquidity_check_enabled", False),
        liquidity_blocking=cfg.get("liquidity_blocking", False),
        liquidity_min_oi_multiple=float(cfg.get("liquidity_min_oi_multiple", 100.0)),
        liquidity_min_depth_ratio=float(cfg.get("liquidity_min_depth_ratio", 2.0)),
        liquidity_max_bid_ask_pct=float(cfg.get("liquidity_max_bid_ask_pct", 0.3)),
        liquidity_max_long_spread_pct=(
            float(cfg["liquidity_max_long_spread_pct"]) if "liquidity_max_long_spread_pct" in cfg else None
        ),
        liquidity_max_short_spread_pct=(
            float(cfg["liquidity_max_short_spread_pct"]) if "liquidity_max_short_spread_pct" in cfg else None
        ),
        liquidity_long_spread_hard_cap=float(cfg.get("liquidity_long_spread_hard_cap", 1.5)),
        liquidity_short_spread_hard_cap=float(cfg.get("liquidity_short_spread_hard_cap", 0.5)),
        liquidity_refuse_unmeasured=bool(cfg.get("liquidity_refuse_unmeasured", False)),
        # Volatility settings
        volatility_check_enabled=cfg.get("volatility_check_enabled", False),
        volatility_blocking=cfg.get("volatility_blocking", False),
        volatility_max_annualized=float(cfg.get("volatility_max_annualized", 5.0)),
        volatility_window_hours=int(cfg.get("volatility_window_hours", 168)),
        # Margin model behind the pre-liq exit
        margin_model=str(cfg.get("margin_model", "cross")).strip().lower(),
        maintenance_margin_rate=_d(cfg.get("maintenance_margin_rate", "0.02")),
        # Margin guard
        max_margin_ratio=_d(cfg.get("max_margin_ratio", "0.75")),
        min_free_equity=(_d(cfg["min_free_equity"]) if "min_free_equity" in cfg else None),
        # Kill switches
        daily_loss_limit_usd=_d(cfg.get("daily_loss_limit_usd", "500")),
        day_rollover_hour_utc=int(cfg.get("day_rollover_hour_utc", 0)),
        # The config key wins; otherwise FUNDING_ARB_HALT_FILE, then a
        # cwd-relative "halt".
        halt_file_path=str(cfg.get("halt_file_path") or default_halt_path()),
        # Gate-state JSON. Default path mirrors what config_api.json references
        # for the single-bot deployment; multi-bot deployments override per
        # mode (e.g. data_ccxt/bot_gate_state_live.json).
        gate_state_path=str(cfg.get("gate_state_path", "data_ccxt/bot_gate_state.json")),
        gate_state_write_interval_sec=int(cfg.get("gate_state_write_interval_sec", 60)),
        # Per-mode liveness heartbeat (sibling of gate-state; one file per mode).
        bot_heartbeat_path=str(cfg.get("bot_heartbeat_path", "data_ccxt/bot_heartbeat.json")),
        bot_heartbeat_write_interval_sec=int(cfg.get("bot_heartbeat_write_interval_sec", 30)),
        daily_pnl_report_enabled=bool(cfg.get("daily_pnl_report_enabled", True)),
        daily_pnl_report_hour_utc=int(cfg.get("daily_pnl_report_hour_utc", 23)),
        # Close-stuck escalation.
        close_stuck_alert_after_attempts=int(cfg.get("close_stuck_alert_after_attempts", 5)),
        close_stuck_remind_hours=float(cfg.get("close_stuck_remind_hours", 6.0)),
        # Pre-fill freshness check. 0.003 = 0.3% deterioration tolerance
        # between scan tick and order placement. Set to 0 to disable.
        max_basis_deterioration_pct=_d(cfg.get("max_basis_deterioration_pct", "0.003")),
        # Price-capped IOC entry legs. Off by default (legacy MARKET path);
        # per-venue bps overrides win over the profile-derived cap.
        entry_price_cap_enabled=bool(cfg.get("entry_price_cap_enabled", False)),
        entry_price_cap_bps={
            str(venue).strip().lower(): _d(bps) for venue, bps in (cfg.get("entry_price_cap_bps") or {}).items()
        },
        entry_price_cap_min_bps=_d(cfg.get("entry_price_cap_min_bps", "25")),
        entry_price_cap_half_spread_multiple=_d(cfg.get("entry_price_cap_half_spread_multiple", "3")),
        # Vol-adjusted sizing on basis_range_24h. Both None = sizing off.
        basis_range_size_start_pct=(
            _d(cfg["basis_range_size_start_pct"]) if cfg.get("basis_range_size_start_pct") is not None else None
        ),
        basis_range_size_end_pct=(
            _d(cfg["basis_range_size_end_pct"]) if cfg.get("basis_range_size_end_pct") is not None else None
        ),
        maker_execution_enabled=bool(cfg.get("maker_execution_enabled", False)),
        maker_fallback_to_market=bool(cfg.get("maker_fallback_to_market", True)),
        maker_hedge_sync_strict=bool(cfg.get("maker_hedge_sync_strict", False)),
        maker_hedge_sync_extra_timeout_sec=int(cfg.get("maker_hedge_sync_extra_timeout_sec", 2)),
        maker_kill_switch_enabled=bool(cfg.get("maker_kill_switch_enabled", False)),
        maker_kill_switch_window_hours=int(cfg.get("maker_kill_switch_window_hours", 24)),
        maker_kill_switch_min_capture_rate=Decimal(str(cfg.get("maker_kill_switch_min_capture_rate", "0.30"))),
        maker_kill_switch_min_fills=int(cfg.get("maker_kill_switch_min_fills", 10)),
        maker_kill_switch_interval_sec=int(cfg.get("maker_kill_switch_interval_sec", 3600)),
        maker_halt_file=str(cfg.get("maker_halt_file", "state/maker_halt")),
        # Runtime delisting / vanished-leg monitor. Defaults match AppSettings
        # - enabled (read-only alert), 5min cadence, 3-miss debounce.
        leg_monitor_enabled=bool(cfg.get("leg_monitor_enabled", True)),
        leg_monitor_interval_sec=int(cfg.get("leg_monitor_interval_sec", 300)),
        leg_monitor_consecutive_misses=int(cfg.get("leg_monitor_consecutive_misses", 3)),
        leg_monitor_unquotable_misses=int(cfg.get("leg_monitor_unquotable_misses", 24)),
        # A2: periodic fee-reconcile loop for open positions. Defaults match
        # AppSettings - 5min cadence, 3min min-age.
        fee_reconcile_enabled=bool(cfg.get("fee_reconcile_enabled", True)),
        fee_reconcile_interval_sec=int(cfg.get("fee_reconcile_interval_sec", 300)),
        fee_reconcile_min_age_sec=int(cfg.get("fee_reconcile_min_age_sec", 180)),
        fee_reconcile_stranded_lookback_sec=int(cfg.get("fee_reconcile_stranded_lookback_sec", 86_400)),
        # Treasury intake: opt-in, disabled by default. When enabled, set
        # treasury_funding_amount_usd > 0 - the bot submits idempotent
        # FundingRequests on margin-rejected opens. treasury_db_url defaults to
        # None (loader leaves it; provider falls back to state_db_url).
        treasury_funding_enabled=bool(cfg.get("treasury_funding_enabled", False)),
        treasury_funding_amount_usd=Decimal(str(cfg.get("treasury_funding_amount_usd", "0"))),
        treasury_funding_currency=str(cfg.get("treasury_funding_currency", "USDT")),
        # Merged over the defaults, not replacing them: a config that names one
        # new USDC venue must not silently un-map hyperliquid. Until now this
        # map was a hardcoded default the loader never read, so a venue that
        # settles in USDC could not be added without a code change -- and the
        # bot would ask for USDT on a lane that only exists in USDC, which the
        # planner answers as "no source".
        treasury_funding_currency_by_venue={
            **DEFAULT_FUNDING_CURRENCY_BY_VENUE,
            **{str(k): str(v) for k, v in (cfg.get("treasury_funding_currency_by_venue") or {}).items()},
        },
        treasury_funding_ev_gate_enabled=bool(cfg.get("treasury_funding_ev_gate_enabled", False)),
        # The lender buffer, split from the entry floor. Absent = the old
        # coupling to `min_free_equity`, so an untouched config behaves exactly
        # as before.
        treasury_protected_buffer_usd=(
            _d(cfg["treasury_protected_buffer_usd"]) if "treasury_protected_buffer_usd" in cfg else None
        ),
        treasury_idle_protected_buffer_usd=(
            _d(cfg["treasury_idle_protected_buffer_usd"]) if "treasury_idle_protected_buffer_usd" in cfg else None
        ),
        dry_run_venue_balances={k: Decimal(str(v)) for k, v in (cfg.get("dry_run_venue_balances") or {}).items()},
        dry_run_capital_epoch=(
            datetime.fromisoformat(str(cfg["dry_run_capital_epoch"])) if cfg.get("dry_run_capital_epoch") else None
        ),
        treasury_routes_path=str(cfg.get("treasury_routes_path", "config_treasury_routes.json")),
        treasury_policy_path=str(cfg.get("treasury_policy_path", "config_treasury.json")),
        treasury_lane_cost_usd={
            **DEFAULT_LANE_COSTS_USD,
            **{k: Decimal(str(v)) for k, v in (cfg.get("treasury_lane_cost_usd") or {}).items()},
        },
        treasury_db_url=(str(cfg["treasury_db_url"]) if cfg.get("treasury_db_url") else None),
    )
