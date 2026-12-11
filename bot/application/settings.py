"""Application-level configuration - typed settings DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.application.services.funding_economics import DEFAULT_LANE_COSTS_USD
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange


@dataclass(frozen=True)
class TelegramSettings:
    bot_token: str = ""
    chat_id: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)


@dataclass(frozen=True)
class DataSettings:
    """Paths to parquet datasets produced by data_daemon."""

    funding_rates_path: str = "data_ccxt/market/funding_rates"
    prices_path: str = "data_ccxt/market/prices_hourly"
    liquidity_path: str = "data_ccxt/market/liquidity"
    # How much funding history the in-memory rate cache keeps.
    funding_cache_retention_days: int = 21


@dataclass(frozen=True)
class DatabaseSettings:
    state_db_url: str = (
        "postgresql+psycopg://funding_bot:funding_bot@localhost:5432/funding_bot"  # pragma: allowlist secret
    )


DEFAULT_FUNDING_CURRENCY_BY_VENUE: Mapping[str, str] = {
    "hyperliquid": "USDC",
    "lighter": "USDC",
    "edgex": "USDC",
}


@dataclass(frozen=True)
class AppSettings:
    """Non-domain runtime settings, composed from sub-settings."""

    dry_run: bool
    max_positions: int
    max_per_exchange: int  # max open positions touching a single exchange
    cooldown_same_symbol_sec: int  # seconds to wait before re-entering a symbol after exit
    position_size_usd: Decimal
    leverage: Decimal
    scan_interval_sec: int
    monitor_interval_sec: int
    trading_dex: tuple[Exchange, ...]
    trading_cex: tuple[Exchange, ...]
    log_file: str
    min_live_spread_hourly: Decimal
    min_entry_score: Decimal  # minimum composite score to enter (0-1)

    # Sub-settings
    telegram: TelegramSettings
    data: DataSettings
    database: DatabaseSettings

    # Trading mode
    # Default DRY_RUN for safety. The loader will override from config.
    # __post_init__ enforces consistency with the legacy `dry_run` flag until
    # that flag is retired in a future migration.
    trading_mode: TradingMode = TradingMode.DRY_RUN

    mirror_live_dsn: str | None = None

    allow_cex_cex: bool = False

    # Liquidity settings
    liquidity_check_enabled: bool = False
    liquidity_blocking: bool = False
    liquidity_min_oi_multiple: float = 100.0  # OI must be 100x position
    liquidity_min_depth_ratio: float = 2.0  # 1% depth must be 2x position
    liquidity_max_bid_ask_pct: float = 0.3  # max 0.3% spread (legacy: applies to both legs)
    # Per-leg overrides (None = fall back to liquidity_max_bid_ask_pct). Set to
    # 0.0 to disable spread blocking on that leg explicitly.
    liquidity_max_long_spread_pct: float | None = None
    liquidity_max_short_spread_pct: float | None = None
    # Hard caps -- applied unconditionally regardless of the per-leg overrides
    # above.
    liquidity_long_spread_hard_cap: float = 1.5
    liquidity_short_spread_hard_cap: float = 0.5
    # Refuse a leg whose measurements are missing rather than passing it. Off
    # by default: what it costs depends entirely on collection coverage, so it
    # is flipped per environment once that is measured.
    liquidity_refuse_unmeasured: bool = False

    # Volatility settings
    volatility_check_enabled: bool = False
    volatility_blocking: bool = False
    volatility_max_annualized: float = 5.0  # 500% annualized
    volatility_window_hours: int = 168  # 7 days

    # Pairs containing any of these venues are excluded from the scan funnel
    # (but the gateway stays registered so existing positions can close).
    excluded_dex_for_scan: tuple[Exchange, ...] = ()

    # "cross": venue-level liquidation distance from the venue's own equity and
    # maintenance margin - what the accounts actually run. "isolated": the
    # per-leg model the backtester uses; at 1x it is a 60%-move stop, not a
    # liquidation guard (14 live closes, hedge intact every time).
    margin_model: str = "cross"
    # Fallback maintenance-margin fraction of notional for a venue that reports
    # none (kucoin, bitget, mexc, bingx). A venue's own figure always wins.
    maintenance_margin_rate: Decimal = Decimal("0.02")

    # Block new entries when used_margin / total_equity exceeds this ratio on
    # either of the two exchanges involved in the trade. Default 0.75 (75%
    # utilisation ceiling).
    max_margin_ratio: Decimal = Decimal("0.75")
    # Optional absolute USD floor on free_margin. None = disabled.
    min_free_equity: Decimal | None = None

    # Daily realized-loss threshold (positive USD, interpreted as "stop opening
    # new positions once today's realized PnL is worse than -X"). Applies to
    # the UTC day starting at `day_rollover_hour_utc`.
    daily_loss_limit_usd: Decimal = Decimal("500")
    day_rollover_hour_utc: int = 0  # 0..23
    # File whose presence halts new entries. Touch to halt, rm to resume.
    halt_file_path: str = "halt"

    # Path to the JSON file the bot writes (atomically) describing the current
    # kill / halt / pre_liq state, consumed by the funding-API's
    # /api/v1/bots/{mode}/gates endpoint. One file per running mode; the API's
    # config_api.json maps mode -> this path.
    gate_state_path: str = "data_ccxt/bot_gate_state.json"
    # How often the WriteGateStateUseCase samples + writes the file. Mirrors
    # the margin-monitor cadence - short enough that the dashboard sees fresh
    # state, long enough that file writes stay cheap.
    gate_state_write_interval_sec: int = 60

    # Per-mode liveness heartbeat
    # Path to the JSON file the bot writes (atomically) describing its liveness
    # + lifecycle state (starting/running/halted/stopped/error), consumed by
    # the funding-API's /api/v1/bots/{mode}/health endpoint. One file per
    # running mode; the API's config_api.json maps mode -> this path.
    bot_heartbeat_path: str = "data_ccxt/bot_heartbeat.json"
    # Cadence of the heartbeat write. Kept short (default 30 s) so the
    # dashboard flips a stopped bot to stale quickly; the API's stale threshold
    # is ~3x this (see BotHeartbeatReader).
    bot_heartbeat_write_interval_sec: int = 30

    # Close-stuck escalation
    # A close that fails this many consecutive times stops spamming one ERROR
    # per tick: the Nth failure sends a single CLOSE STUCK escalation, after
    # which only a reminder every close_stuck_remind_hours goes out until the
    # position closes (an INFO "close recovered" is sent if it had escalated).
    # Counters are in-memory - a restart re-escalates after N fresh failures.
    close_stuck_alert_after_attempts: int = 5
    close_stuck_remind_hours: float = 6.0

    # Daily PnL report
    # When enabled (and Telegram is configured) the bot fires a daily
    # realized-PnL summary into the operator's Telegram chat at
    # ``daily_pnl_report_hour_utc:00``. Default 23 UTC = report just before the
    # day ends (DailyPnLTracker sums since today's rollover, so 23:00 covers
    # ~23 h of activity).
    daily_pnl_report_enabled: bool = True
    daily_pnl_report_hour_utc: int = 23  # 0..23

    # Pre-fill freshness check
    # Between scan_tick (when entry_basis is measured against orderbook mid)
    # and place_order (when MARKET fills happen), 5-15 seconds pass for
    # leverage setup, order construction, and fill. On thin pairs (Aster
    # small-caps) prices can drift 0.2-0.5% in this window.
    max_basis_deterioration_pct: Decimal = Decimal("0.003")

    # Live entry legs were naked MARKET orders. Measured on 204 entry fills
    # against the scoring mid: median +7.49 bps, worst +121.9 bps.
    entry_price_cap_enabled: bool = False
    entry_price_cap_bps: Mapping[str, Decimal] = field(default_factory=dict)
    entry_price_cap_min_bps: Decimal = Decimal("25")
    entry_price_cap_half_spread_multiple: Decimal = Decimal("3")

    # Vol-adjusted sizing on basis_range_24h
    # Linear ramp on pre-entry 24h basis range (max-min basis pct):
    #   range <= start -> size_mult = 1.0 (full notional)
    #   range in [start, end] -> linear interpolation 1.0 -> 0.0
    #   range >= end -> size_mult = 0 (entry skipped)
    #
    # Both None disables sizing.
    basis_range_size_start_pct: Decimal | None = None
    basis_range_size_end_pct: Decimal | None = None

    # Interval between reconciliation ticks (queries exchange for UNKNOWN
    # orders). 180s default is comfortably above the grace_period (30s) so
    # in-flight orders have time to settle.
    reconcile_interval_sec: int = 180
    reconcile_grace_period_sec: int = 30
    reconcile_not_found_grace_sec: int = 300  # 5 min

    # A2: Periodic fee-reconcile loop for open positions
    # Open positions whose entry orders returned ``fees=0`` inline get their
    # fees refreshed against gateway.fetch_order_fees on a cadence. Default 5
    # min: read-only loop, gateway rate-limits tolerant. 3-min `min_age`
    # shields against exchange trade-indexer lag - calling fetch_order_fees on
    # a too-young order returns nothing and the use case would fall back to a
    # DEFAULT estimate that then blocks a future EXCHANGE update via provenance
    # ordering.
    fee_reconcile_enabled: bool = True
    fee_reconcile_interval_sec: int = 300
    fee_reconcile_min_age_sec: int = 180
    # The sweep also revisits fills no OPEN position leads to (rolled-back
    # entries, FAILED half-opens) filled inside this window. 0 disables that
    # pass.
    fee_reconcile_stranded_lookback_sec: int = 86_400

    # Global on/off for the maker-first executor path.
    maker_execution_enabled: bool = False
    # Per-leg knobs forwarded to MakerConfig inside the executor.
    #
    # `maker_fallback_to_market`: when False, no-fill on the maker limit leaves
    # the leg failed instead of falling back to MARKET.
    maker_fallback_to_market: bool = True
    maker_hedge_sync_strict: bool = False
    maker_hedge_sync_extra_timeout_sec: int = 2
    maker_kill_switch_enabled: bool = False
    maker_kill_switch_window_hours: int = 24
    maker_kill_switch_min_capture_rate: Decimal = Decimal("0.30")
    maker_kill_switch_min_fills: int = 10
    maker_kill_switch_interval_sec: int = 3600  # hourly monitor cadence
    maker_halt_file: str = "state/maker_halt"

    # Position leg monitor
    # Periodically probes both legs of every OPEN position; if a symbol
    # vanishes from an exchange's tradable markets (delisting / market-list
    # churn) for `consecutive_misses` checks in a row, edge-triggers a Telegram
    # alert (one-sided exposure risk). Detection + alert only - it never
    # auto-closes (force-close of the surviving leg is a separate, flag-gated
    # follow-up).
    leg_monitor_enabled: bool = True
    leg_monitor_interval_sec: int = 300
    leg_monitor_consecutive_misses: int = 3
    # A leg the venue REFUSES to quote without saying why: ambiguous, so it
    # needs to persist - 24 checks is two hours at the default cadence. It is
    # not a way to stay quiet: phemex refused 3546 times over seven days and
    # nothing escalated, because an unclassifiable refusal was treated as
    # "fine" instead of counted.
    leg_monitor_unquotable_misses: int = 24

    # Treasury intake (bot caller integration)
    # When a margin-rejected open detects insufficient capital on a venue, the
    # bot submits an idempotent FundingRequest (fire-and-forget) so the next
    # scan-tick can find the topped-up balance. Disabled by default - set both
    # the URL and a positive amount to enable.
    treasury_funding_enabled: bool = False
    treasury_funding_amount_usd: Decimal = Decimal(0)
    # Default settlement currency for funding intents.
    treasury_funding_currency: str = "USDT"
    treasury_funding_currency_by_venue: Mapping[str, str] = field(
        default_factory=lambda: dict(DEFAULT_FUNDING_CURRENCY_BY_VENUE)
    )
    treasury_db_url: str | None = None  # None -> use database.state_db_url
    # Per-venue seed balances for dry_run's simulated capital.
    dry_run_venue_balances: Mapping[str, Decimal] = field(default_factory=dict)
    # Where the simulated treasury reads the rail table and the policy it plans
    # with. Same files the live coordinator uses; mounted read-only.
    dry_run_capital_epoch: datetime | None = None
    treasury_routes_path: str = "config_treasury_routes.json"
    treasury_policy_path: str = "config_treasury.json"
    # Request a top-up for a margin-skipped candidate only when its expected
    # net over the scorer's horizon exceeds the lane cost of every starved leg
    # venue (`funding_economics`).
    #
    # The rule the venue study arrived at.
    min_expected_net_usd: Decimal = Decimal(0)
    treasury_funding_ev_gate_enabled: bool = False
    treasury_lane_cost_usd: Mapping[str, Decimal] = field(default_factory=lambda: dict(DEFAULT_LANE_COSTS_USD))
    # What a venue keeps back from the treasury. Until now this was
    # `min_free_equity` -- one number doing three jobs: the entry floor, the
    # top-up target, and every SOURCE venue's protected buffer.
    treasury_protected_buffer_usd: Decimal | None = None
    # The buffer for a venue with no open leg. An idle venue needs no entry
    # reserve -- a candidate that wants it triggers a top-up to it -- so
    # holding 450 there is capital useless from both sides (under the floor to
    # enter, inside the buffer to lend; apex/coinw/edgex sat at exactly 360 for
    # a month that way).
    treasury_idle_protected_buffer_usd: Decimal | None = None

    @property
    def state_db_url(self) -> str:
        return self.database.state_db_url

    def __post_init__(self) -> None:  # pragma: no cover - validation guards; covered by config_validator unit tests
        errors: list[str] = []
        if self.max_positions < 1:
            errors.append(f"max_positions must be >= 1, got {self.max_positions}")
        if self.max_per_exchange < 1:
            errors.append(f"max_per_exchange must be >= 1, got {self.max_per_exchange}")
        if self.cooldown_same_symbol_sec < 0:
            errors.append(f"cooldown_same_symbol_sec must be >= 0, got {self.cooldown_same_symbol_sec}")
        if self.position_size_usd <= 0:
            errors.append(f"position_size_usd must be > 0, got {self.position_size_usd}")
        if self.leverage <= 0:
            errors.append(f"leverage must be > 0, got {self.leverage}")
        if self.margin_model not in ("cross", "isolated"):
            errors.append(f"margin_model must be 'cross' or 'isolated', got {self.margin_model!r}")
        if not (0 <= self.maintenance_margin_rate < 1):
            errors.append(f"maintenance_margin_rate must be in [0, 1), got {self.maintenance_margin_rate}")
        if self.scan_interval_sec < 1:
            errors.append(f"scan_interval_sec must be >= 1, got {self.scan_interval_sec}")
        if not self.trading_dex and not self.allow_cex_cex:
            # A pure-CEX universe is legitimate exactly when the flag says so;
            # without it an empty dex list is still the misconfiguration it
            # always was.
            errors.append("trading_dex must not be empty")
        if not self.trading_cex:
            errors.append("trading_cex must not be empty")
        if self.min_live_spread_hourly < 0:
            errors.append(f"min_live_spread_hourly must be >= 0, got {self.min_live_spread_hourly}")
        if self.max_basis_deterioration_pct < 0:
            errors.append(f"max_basis_deterioration_pct must be >= 0, got {self.max_basis_deterioration_pct}")
        if self.entry_price_cap_min_bps < 0:
            errors.append(f"entry_price_cap_min_bps must be >= 0, got {self.entry_price_cap_min_bps}")
        if self.entry_price_cap_half_spread_multiple < 0:
            errors.append(
                f"entry_price_cap_half_spread_multiple must be >= 0, got {self.entry_price_cap_half_spread_multiple}"
            )
        for venue, bps in self.entry_price_cap_bps.items():
            if bps <= 0:
                errors.append(f"entry_price_cap_bps[{venue!r}] must be > 0, got {bps}")
        if self.close_stuck_alert_after_attempts < 1:
            errors.append(
                f"close_stuck_alert_after_attempts must be >= 1, got {self.close_stuck_alert_after_attempts}"
            )
        if self.close_stuck_remind_hours <= 0:
            errors.append(f"close_stuck_remind_hours must be > 0, got {self.close_stuck_remind_hours}")
        if self.fee_reconcile_interval_sec < 1:
            errors.append(f"fee_reconcile_interval_sec must be >= 1, got {self.fee_reconcile_interval_sec}")
        if self.fee_reconcile_min_age_sec < 0:
            errors.append(f"fee_reconcile_min_age_sec must be >= 0, got {self.fee_reconcile_min_age_sec}")
        if self.fee_reconcile_stranded_lookback_sec < 0:
            errors.append(
                f"fee_reconcile_stranded_lookback_sec must be >= 0, got {self.fee_reconcile_stranded_lookback_sec}"
            )
        if self.leg_monitor_interval_sec < 1:
            errors.append(f"leg_monitor_interval_sec must be >= 1, got {self.leg_monitor_interval_sec}")
        if self.leg_monitor_consecutive_misses < 1:
            errors.append(f"leg_monitor_consecutive_misses must be >= 1, got {self.leg_monitor_consecutive_misses}")
        if self.leg_monitor_unquotable_misses < 1:
            errors.append(f"leg_monitor_unquotable_misses must be >= 1, got {self.leg_monitor_unquotable_misses}")
        if (
            self.basis_range_size_start_pct is not None
            and self.basis_range_size_end_pct is not None
            and self.basis_range_size_end_pct <= self.basis_range_size_start_pct
        ):
            errors.append(
                f"basis_range_size_end_pct ({self.basis_range_size_end_pct}) must be "
                f"> basis_range_size_start_pct ({self.basis_range_size_start_pct})"
            )

        # trading_mode must be a TradingMode enum value (loader responsibility,
        # but check here defensively for direct instantiations in tests). mypy
        # sees this as unreachable because the field is typed TradingMode, but
        # we want the runtime check for call sites that pass raw strings from
        # JSON config.
        if not isinstance(self.trading_mode, TradingMode):
            errors.append(  # type: ignore[unreachable]
                f"trading_mode must be a TradingMode, got {type(self.trading_mode).__name__}"
            )

        # Back-compat: if the caller passed only the legacy `dry_run` flag and
        # left `trading_mode` at its default DRY_RUN, auto-reconcile
        # trading_mode to LIVE when dry_run=False. Callers that pass both
        # explicitly still get the strict consistency check below, so this only
        # relaxes the implicit-default case.
        if (
            isinstance(self.trading_mode, TradingMode)
            and not self.dry_run
            and self.trading_mode is TradingMode.DRY_RUN
        ):
            object.__setattr__(self, "trading_mode", TradingMode.LIVE)

        # Consistency between legacy `dry_run` flag and `trading_mode`. This
        # catches the remaining inconsistent explicit cases; when `dry_run` is
        # retired the check is deleted.
        if isinstance(self.trading_mode, TradingMode):
            if self.dry_run and self.trading_mode is not TradingMode.DRY_RUN:
                errors.append(f"inconsistent settings: dry_run=True but trading_mode={self.trading_mode.value!r}")
            if not self.dry_run and self.trading_mode is TradingMode.DRY_RUN:
                errors.append("inconsistent settings: dry_run=False but trading_mode='dry_run'")

        if errors:
            raise ValueError(f"Invalid AppSettings: {'; '.join(errors)}")
