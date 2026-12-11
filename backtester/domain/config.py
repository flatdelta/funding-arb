"""BacktestConfig - parameters for one backtest run."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from backtester.domain.ranking_model import RankingModel
from bot.domain.services.config import ExitConfig, FilterConfig, ScoringConfig
from bot.domain.value_objects.symbol import ExchangePair


# ADDING A NEW EXCHANGE: you MUST add it here (and to _DEFAULT_SLIPPAGE_PARAMS)
# with a live-measured value.
_DEFAULT_SLIPPAGE_BPS: dict[str, Decimal] = {
    "aster": Decimal("20"),  # live 17.6 bps (n=49) - keep 20 (conservative)
    "binance": Decimal("5"),  # live 6.8 bps (n=33)
    "okx": Decimal("8"),  # live 0.5 bps (n=7) - keep 8 (conservative; thin live sample)
    "bybit": Decimal("12"),
    "bitget": Decimal("12"),
    "hyperliquid": Decimal("15"),
    "lighter": Decimal("25"),
}

# A traded venue absent from the slippage tables gets this (not 0): a
# conservative thin-venue penalty so an un-calibrated new exchange can never
# silently inflate bt PnL. Replace with a real live-measured value (see above).
_UNCALIBRATED_SLIPPAGE_BPS: Decimal = Decimal("20")


@dataclass(frozen=True)
class SlippageParams:
    """Lognormal distribution params for the "sampled" slippage model."""

    mean_bps: Decimal
    stddev_bps: Decimal


_DEFAULT_SLIPPAGE_PARAMS: dict[str, SlippageParams] = {
    "aster": SlippageParams(mean_bps=Decimal("18"), stddev_bps=Decimal("9")),
    "binance": SlippageParams(mean_bps=Decimal("14"), stddev_bps=Decimal("12")),
    "okx": SlippageParams(mean_bps=Decimal("10"), stddev_bps=Decimal("8")),
    "bybit": SlippageParams(mean_bps=Decimal("12"), stddev_bps=Decimal("12")),
    "bitget": SlippageParams(mean_bps=Decimal("12"), stddev_bps=Decimal("12")),
    "hyperliquid": SlippageParams(mean_bps=Decimal("15"), stddev_bps=Decimal("10")),
    "lighter": SlippageParams(mean_bps=Decimal("22"), stddev_bps=Decimal("12")),
}


@dataclass(frozen=True)
class StaleFilterConfig:
    """Reject (symbol, exchange) at scan time when the recent price tail is frozen - the symptom of a
    thinly traded perp that hasn't seen a fill recently and whose mark price lags any peer-exchange
    move.
    """

    enabled: bool = True
    min_freeze_hours: int = 3
    lookback_hours: int = 24


@dataclass(frozen=True)
class SlippageConfig:
    """Per-exchange fill-cost model for the backtester."""

    enabled: bool = True
    model: str = "flat"
    bps_by_exchange: dict[str, Decimal] = field(default_factory=lambda: dict(_DEFAULT_SLIPPAGE_BPS))
    params_by_exchange: dict[str, SlippageParams] = field(default_factory=lambda: dict(_DEFAULT_SLIPPAGE_PARAMS))
    # Multiplier on the measured half-spread for model="worst_case_spread". 1.0
    # = the realistic worst-case taker cost (cross from mid to the touch); 2.0
    # charges the full bid-ask on every fill for extra margin of safety.
    worst_case_spread_factor: Decimal = Decimal(1)
    # Calibration for model="book_impact". The raw formula (half-spread + 100 *
    # notional / depth_usd) gave a median 6.39 bps against the 7.49 actually
    # paid on 174 live fills matched to a book snapshot; 1.17 restores the
    # median.
    book_impact_factor: Decimal = Decimal("1.17")


@dataclass(frozen=True)
class MakerFillModelConfig:
    enabled: bool = False
    model: str = "capture_rate_per_venue"
    capture_rate_by_exchange: dict[str, Decimal] = field(default_factory=dict)
    default_capture_rate: Decimal = Decimal("0.6")

    def __post_init__(self) -> None:
        # Validate capture rates are valid probabilities. Clamping silently
        # would mask config bugs; raise instead so calibration errors are
        # surfaced immediately.
        if not (Decimal(0) <= self.default_capture_rate <= Decimal(1)):
            raise ValueError(f"default_capture_rate must be in [0, 1], got {self.default_capture_rate}")
        for venue, rate in self.capture_rate_by_exchange.items():
            if not (Decimal(0) <= rate <= Decimal(1)):
                raise ValueError(f"capture_rate_by_exchange[{venue!r}] must be in [0, 1], got {rate}")
        if self.model != "capture_rate_per_venue":
            raise ValueError(
                f"unsupported maker_fill_model: {self.model!r} (only 'capture_rate_per_venue' is implemented)"
            )


@dataclass(frozen=True)
class BacktestConfig:
    """Full config for one backtest run."""

    # Strategy params (same VOs as live bot)
    scoring: ScoringConfig
    filters: FilterConfig
    exit: ExitConfig

    # Simulation params
    start: datetime
    end: datetime
    initial_capital_usd: Decimal = Decimal("2500")
    position_size_usd: Decimal = Decimal("600")
    max_positions: int = 4
    # How often the simulated bot looks at the market.
    #
    # At 5 minutes the same window returns the SAME SIX TRADES: same symbols,
    # same venues, same basis, same fees, entries moved by five to ten minutes.
    tick_interval_minutes: int = 15

    # Exchange combos to test
    exchange_pairs: tuple[ExchangePair, ...] = ()

    # Fee overrides (fraction, not percent)
    fee_overrides: dict[str, Decimal] = field(default_factory=dict)

    # Flags matching live bot behavior
    ignore_basis_pnl: bool = False  # count funding + basis PnL (parity with live bot)
    min_entry_score: Decimal = Decimal("0.4")

    # Symbol filter / debug
    symbol_filter: frozenset[str] = field(default_factory=frozenset)  # whitelist
    symbol_blacklist: frozenset[str] = field(default_factory=frozenset)  # excluded from universe
    debug_symbols: frozenset[str] = field(default_factory=frozenset)

    # Liquidation modeling (per-leg, isolated margin)
    leverage: Decimal = Decimal("3")
    maintenance_margin_rate: Decimal = Decimal("0.005")
    enable_liquidation: bool = True
    # Phantom-liquidation guard: when one leg is liquidated, the surviving leg
    # cannot realize its full mark-to-market gain in real life - the hedge has
    # broken and the bot has to close the surviving leg under chaotic conditions
    # (slippage, ADL, empty book). Default model: surviving leg exits AT ENTRY
    # PRICE (zero basis-PnL contribution) plus a flat hedge-break penalty as
    # additional fees representing slippage during the close.
    phantom_liquidation_zero_surviving_leg: bool = True
    liquidation_hedge_break_pct: Decimal = Decimal("0.02")

    max_per_exchange: int = 3  # max positions on a single exchange
    cooldown_same_symbol_hours: Decimal = Decimal("1")  # cooldown after any exit
    min_live_spread_hourly: Decimal = Decimal("0.0001")  # min spread to enter

    # Fill-cost slippage model.
    slippage: SlippageConfig = field(default_factory=SlippageConfig)

    # Liquidity entry gate. When `liquidity_gating_enabled`, _scan_and_score
    # drops a candidate if EITHER leg's liquidity snapshot at entry fails the
    # OI / depth / spread predicate - a faithful mirror of the production
    # `ParquetLiquidityChecker._check`.
    liquidity_gating_enabled: bool = False
    liquidity_min_oi_multiple: float = 100.0
    liquidity_min_depth_ratio: float = 2.0
    liquidity_max_bid_ask_pct: float = 0.3
    liquidity_long_spread_hard_cap: float = 1.5
    liquidity_short_spread_hard_cap: float = 0.5
    # Mirrors production's `liquidity_refuse_unmeasured`: when a leg reports no
    # depth / no OI / no spread at all, refuse the pair instead of skipping
    # that sub-check.
    liquidity_refuse_unmeasured: bool = False

    # Exit fill-lag, in hours. The exit DECISION is made at tick `now` from
    # prices knowable at `now`, but the close FILL is taken from the price
    # observable `exit_fill_lag_hours` later.
    exit_fill_lag_hours: Decimal = Decimal("1")

    # R1 (research backlog): use pessimistic taker-fill basis in scoring. When
    # True, entry_basis = (short_bid - long_ask) / mid using the slippage
    # bps_by_exchange as half-spread proxy, instead of the symmetric mid-to-mid
    # formula.
    pessimistic_basis_enabled: bool = False
    # Scale factor on the slippage bps used as half-spread proxy. Slippage bps
    # include both bid-ask crossing and book-consumption / queue cost; the pure
    # top-of-book half-spread is typically smaller. factor=0.5 uses half the
    # slippage bps; factor=1.0 uses full.
    pessimistic_basis_bps_factor: Decimal = Decimal(1)
    # WHICH static half-spread table the pessimistic basis reads. "profile" is
    # `ExchangeProfile.half_spread_bps`, the table the live scorer itself uses,
    # and is the default because the backtester is supposed to mirror live:
    # running a BOT config (config.live.json, config.dry_run.json) through the
    # backtester is how every live-mirror study is done.
    pessimistic_basis_table: str = "profile"

    # Reject scan candidates whose price stream is frozen - see
    # StaleFilterConfig docstring.
    stale_filter: StaleFilterConfig = field(default_factory=StaleFilterConfig)

    # Reject scan candidates whose pre-entry basis range over the last 24h
    # exceeds this threshold (in percent).
    max_basis_range_24h_pct: Decimal | None = None

    # Reject scan candidates where the absolute 12h funding acceleration on
    # EITHER leg exceeds this threshold (per-hour rate units, not annualised).
    # Captures pairs where funding is rapidly diverging (Cohen's d ~-0.93 on
    # loose-config bt).
    max_abs_funding_accel_12h: Decimal | None = None

    # Volatility-adjusted sizing: linear ramp on `basis_range_24h_pct`. range
    # <= start -> size_mult = 1.0 (full notional) range in [start, end] ->
    # linear interpolation to 0 range >= end -> size_mult = 0 (excluded).
    # Continuous alternative to the binary `max_basis_range_24h_pct` filter;
    # trades aren't dropped, just down-sized - preserves cooldown semantics and
    # avoids cascade to next-best candidates.
    basis_range_size_start_pct: Decimal | None = None
    basis_range_size_end_pct: Decimal | None = None

    entry_phase_max_hours: Decimal | None = None
    entry_phase_min_hours: Decimal | None = None
    ranking_model: RankingModel | None = None

    # WHICH leg's settlement the gate measures against. `nearest` is the
    # issue's definition (the first settlement the position collects); `coarse`
    # is the leg with the longer interval, where the missed settlement is
    # actually expensive - on aster's 393 hourly-settling symbols the
    # nearest-leg phase is at most an hour away and worth ~3% of a 29h hold's
    # funding, against ~28% for an 8h leg.
    entry_phase_leg: str = "nearest"

    maker_fill_model: MakerFillModelConfig = field(default_factory=lambda: MakerFillModelConfig())
