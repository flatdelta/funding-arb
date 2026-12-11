"""Simulator - backtest engine."""

from __future__ import annotations

import asyncio
import math
import platform
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

import structlog

from backtester.data.historical_data import HistoricalLiquidity, HistoricalPrices
from backtester.domain.config import _UNCALIBRATED_SLIPPAGE_BPS, BacktestConfig, SlippageConfig
from backtester.domain.ranking_model import feature_values
from backtester.domain.result import AggregatedBacktestResult, BacktestResult
from backtester.domain.trade_features import EntryPhase, hours_to_next_settlement
from backtester.engine.liquidity_gate import passes_liquidity
from backtester.engine.spread_cache import FastRateStats, PrecomputedSpreads
from backtester.engine.state import SimulationState
from bot.application.ports.rate_repository import RateRepository
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.pair_stats import PairStats
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import FeeSchedule
from bot.domain.services.entry_cost import BOOK_IMPACT, book_impact_bps
from bot.domain.services.exit_policy import ExitPolicy, ExitTick
from bot.domain.services.liquidation_policy import LiquidationPolicy
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.sizing import basis_range_size_multiplier
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import FeeRate, Ratio, SlippagePct
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol
from bot.infrastructure.exchanges.profiles import all_profiles as _all_profiles


logger = structlog.get_logger("backtester.engine")


# Default taker fees per exchange. Pulled from the `ExchangeProfile` registry
# (G.1) so the backtester and the live bot share one source of truth instead of
# two separate dicts that could drift.
_DEFAULT_TAKER_FEES: dict[str, Decimal] = {
    name: profile.default_taker_fee for name, profile in _all_profiles().items()
}
_DEFAULT_TAKER_FEES.setdefault("bybit", Decimal("0.00055"))

_MAX_ENTRY_BASIS_DIVERGENCE = Decimal("0.20")

# Rate history the engine needs before the window opens, so the spread cache
# has something to average on the first tick. Exported because the loader sizes
# its partition window from it - if the two ever disagree, the run either reads
# partitions it never touches or starves the first day's averages, and only one
# of those is visible.
RATE_WARMUP_DAYS = 7

# Below this many runs the fork-pool startup cost dominates the per-run
# simulation time, so the parallel path is a net loss.
_AGGREGATED_PARALLEL_MIN_RUNS = 4


# Main entry point


async def run_backtest(
    config: BacktestConfig,
    rate_repo: RateRepository,
    prices: HistoricalPrices,
    derived_intervals: dict[str, int] | None = None,
    rng: random.Random | None = None,
    *,
    liquidity: HistoricalLiquidity | None = None,
) -> BacktestResult:
    """Run one complete backtest. Returns the result."""
    tick_engine = _BacktestEngine(config, rate_repo, prices, rng=rng, liquidity=liquidity)
    try:
        return await tick_engine.run()
    finally:
        await tick_engine.close()


async def run_backtest_aggregated(
    config: BacktestConfig,
    rate_repo: RateRepository,
    prices: HistoricalPrices,
    derived_intervals: dict[str, int] | None = None,
    *,
    runs: int,
    seed: int | None = None,
    workers: int | None = None,
    liquidity: HistoricalLiquidity | None = None,
) -> AggregatedBacktestResult:
    """Run the backtest `runs` times with deterministic sub-seeds and aggregate. Useful (only) when
    slippage.model="sampled" -- for flat every run is identical, so callers should just use
    run_backtest.
    """
    if runs < 1:
        raise ValueError(f"runs must be >= 1, got {runs}")
    # PRNG below is for simulation reproducibility, not cryptography.
    master = random.Random(seed)  # noqa: S311
    sub_seeds = [master.randrange(2**31) for _ in range(runs)]

    use_parallel = (
        workers is not None and workers > 1 and runs >= _AGGREGATED_PARALLEL_MIN_RUNS and platform.system() == "Linux"
    )

    if workers is not None and workers > 1 and not use_parallel:
        logger.info(
            "aggregated_parallel_skipped",
            runs=runs,
            workers=workers,
            platform=platform.system(),
            reason="non_linux" if platform.system() != "Linux" else "below_min_runs",
        )

    if use_parallel:
        from backtester.engine.aggregated_parallel import run_aggregated_parallel

        assert workers is not None
        logger.info("aggregated_parallel_start", runs=runs, workers=workers)
        individual_from_mp = await asyncio.to_thread(
            run_aggregated_parallel,
            config,
            rate_repo,
            prices,
            derived_intervals,
            sub_seeds,
            workers,
            liquidity,
        )
        return AggregatedBacktestResult.from_runs(individual_from_mp)

    individual: list[BacktestResult] = []
    for sub_seed in sub_seeds:
        sub_rng = random.Random(sub_seed)  # noqa: S311
        result = await run_backtest(
            config, rate_repo, prices, derived_intervals=derived_intervals, rng=sub_rng, liquidity=liquidity
        )
        individual.append(result)
    return AggregatedBacktestResult.from_runs(individual)


# Engine class - decomposed into phases


class _BacktestEngine:
    """Encapsulates one backtest run with per-phase methods."""

    def __init__(
        self,
        config: BacktestConfig,
        rate_repo: RateRepository,
        prices: HistoricalPrices,
        *,
        rng: random.Random | None = None,
        liquidity: HistoricalLiquidity | None = None,
    ) -> None:
        self._config = config
        self._prices = prices
        self._liquidity = liquidity if liquidity is not None else HistoricalLiquidity()
        # Owned by the engine: every fill in this run draws from this rng.
        # Tests pin it to a seed; production runs that don't care leave
        # rng=None and get a fresh non-reproducible source.
        self._rng = rng if rng is not None else random.Random()  # noqa: S311
        self._scorer = CompositeScorer(config.scoring)
        # Static half-spread table the pessimistic basis reads: the live
        # scorer's profile table, or the legacy fill-model table.
        self._scoring_half_spread_bps: dict[str, Decimal] = (
            {name: p.half_spread_bps for name, p in _all_profiles().items()}
            if config.pessimistic_basis_table == "profile"
            else dict(config.slippage.bps_by_exchange)
        )
        self._filter = OpportunityFilter(config.filters)
        self._exit_policy = ExitPolicy(config.exit)
        self._liq_policy = LiquidationPolicy(
            leverage=config.leverage,
            maintenance_rate=config.maintenance_margin_rate,
        )
        self._state = SimulationState(position_size_usd=config.position_size_usd)
        self._rate_repo = rate_repo
        self._spread_cache = PrecomputedSpreads()
        # {position_id: {exchange: last settlement instant}} - the simulator's
        # stand-in for live's funding ledger, read by the exit policy's
        # settlement-phase gate. Bounded by the run's trade count; two entries
        # per position, so it stays negligible even on a full-period sweep.
        self._last_settlement: dict[str, dict[str, datetime]] = {}

        # Pre-extract filter thresholds for hot loop
        self._min_data_hours = (
            Decimal(config.filters.min_rate_history_hours.value)
            if hasattr(config.filters.min_rate_history_hours, "value")
            else Decimal(config.filters.min_rate_history_hours)
        )
        self._min_apr_3d = config.filters.min_avg_spread_3d_apr.fraction
        self._min_stability_3d = config.filters.min_rate_stability_3d.fraction

        # Unified cooldown: {symbol_str: earliest_reentry_time} Set after liquidations
        # (4h) and normal exits (config.cooldown_same_symbol_hours)
        self._cooldowns: dict[str, datetime] = {}

        # Counter for staleness-rejected scan candidates (logged at run end).
        self._stale_skipped_total: int = 0
        # Counter for basis-range-filter rejected candidates.
        self._basis_range_skipped_total: int = 0
        # Counter for funding-accel filter rejected candidates.
        self._funding_accel_skipped_total: int = 0
        self._entry_phase_skipped_total: int = 0
        # Counter for liquidity-gate rejected candidates.
        self._liquidity_skipped_total: int = 0

    async def close(self) -> None:
        pass

    async def run(self) -> BacktestResult:
        """Execute the full backtest."""
        config = self._config
        state = self._state

        # Discover symbols (optionally filtered)
        all_symbols = list(self._prices.symbols())
        if not all_symbols:  # pragma: no cover - prices dataset is non-empty on every real run; rate-repo fallback for empty-price datasets
            for pair in config.exchange_pairs:
                syms = await self._rate_repo.list_symbols_for_exchange(pair.long_exchange)
                all_symbols.extend(syms)
            all_symbols = list(set(all_symbols))

        # Apply symbol filter if specified
        if config.symbol_filter:
            before = len(all_symbols)
            all_symbols = [s for s in all_symbols if str(s).upper() in config.symbol_filter]
            logger.info(
                "symbol_filter_applied", before=before, after=len(all_symbols), filter=list(config.symbol_filter)
            )

        # Apply symbol blacklist if specified (removes outliers like DAMUSDT pump-and-dump)
        if config.symbol_blacklist:
            before = len(all_symbols)
            all_symbols = [s for s in all_symbols if str(s).upper() not in config.symbol_blacklist]
            logger.info(
                "symbol_blacklist_applied",
                before=before,
                after=len(all_symbols),
                blacklist=list(config.symbol_blacklist),
            )

        # Build spread cache
        warmup_days = RATE_WARMUP_DAYS
        span_days = max(1, int((config.end - config.start).total_seconds() / 86400) + 1)
        combos = await self._spread_cache.build(
            symbols=all_symbols,
            pairs=list(config.exchange_pairs),
            rate_repo=self._rate_repo,
            until=config.end,
            lookback_days=span_days + warmup_days,
        )
        logger.info("backtest_started", symbols=len(all_symbols), combos=combos)

        # Main loop
        tick_delta = timedelta(minutes=config.tick_interval_minutes)
        current = config.start
        tick_count = 0

        import time as _time

        total_ticks = int((config.end - config.start).total_seconds() / 60 / config.tick_interval_minutes) + 1
        sim_start = _time.monotonic()

        while current <= config.end:
            tick_count += 1

            if tick_count == 1 or tick_count % 100 == 0:
                elapsed = _time.monotonic() - sim_start
                rate = tick_count / elapsed if elapsed > 0 else 0.0
                remaining = (total_ticks - tick_count) / rate if rate > 0 else 0.0
                logger.info(
                    "backtest_progress",
                    tick=tick_count,
                    total=total_ticks,
                    pct=round(100 * tick_count / total_ticks, 1),
                    open=state.open_count,
                    closed=state.result.total_trades,
                    elapsed_s=round(elapsed, 1),
                    eta_s=round(remaining, 1),
                )

            tick_start = current - tick_delta

            # Accrue funding
            await self._accrue_funding(tick_start, current)

            # Scan candidates
            scored = self._scan_and_score(all_symbols, current)

            # Liquidation check (per-leg isolated margin)
            if config.enable_liquidation:
                self._check_liquidations(current)

            # Evaluate exits
            self._evaluate_exits(scored, current)

            # Open new positions
            self._open_positions(scored, current)

            current += tick_delta

        # Close remaining at end
        self._close_remaining()

        days = Decimal((config.end - config.start).total_seconds()) / Decimal(86400)
        state.result.finalize(config.initial_capital_usd, days)

        logger.info(
            "backtest_complete",
            ticks=tick_count,
            trades=state.result.total_trades,
            pnl=float(state.result.total_pnl),
            win_rate=float(state.result.win_rate),
            monthly_pct=float(state.result.monthly_return_pct),
            stale_filter_skipped=self._stale_skipped_total,
            basis_range_skipped=self._basis_range_skipped_total,
            funding_accel_skipped=self._funding_accel_skipped_total,
            liquidity_skipped=self._liquidity_skipped_total,
            entry_phase_skipped=self._entry_phase_skipped_total,
        )
        return state.result

    # Debug helper

    def _is_debug(self, symbol: Symbol) -> bool:
        """Check if this symbol has verbose debug logging enabled."""
        return str(symbol).upper() in self._config.debug_symbols

    def _book_impact_bps(self, symbol: Symbol, exchange: Exchange, at: datetime, notional: Decimal) -> Decimal | None:
        """Taker cost from the measured book, INCLUDING the cost of size."""
        snap = self._liquidity.snapshot_at(symbol=symbol, exchange=exchange, at=at)
        if snap is None:
            return None
        _, depth_usd, bid_ask_pct = snap[0], snap[1], snap[2]
        return book_impact_bps(
            bid_ask_pct=Decimal(str(bid_ask_pct)),
            depth_usd=Decimal(str(depth_usd)),
            notional_usd=notional,
            factor=self._config.slippage.book_impact_factor,
        )

    def _scoring_crossing_bps(self, symbol: Symbol, exchange: Exchange, at: datetime) -> Decimal:
        """One leg's crossing cost as the SCORER prices it, in bps."""
        config = self._config
        if config.filters.scoring_cost_model == BOOK_IMPACT:
            book = self._book_impact_bps(symbol, exchange, at, config.position_size_usd)
            if book is not None:
                return book
        return self._scoring_half_spread_bps.get(exchange.name, Decimal(0)) * config.pessimistic_basis_bps_factor

    def _adverse_bps(self, symbol: Symbol, exchange: Exchange, at: datetime) -> Decimal | None:
        """Worst-case taker fill cost (bps) from the measured top-of-book spread."""
        snap = self._liquidity.snapshot_at(symbol=symbol, exchange=exchange, at=at)
        if snap is None:
            return None
        bid_ask_pct = snap[2]  # (oi_usd, depth_usd, bid_ask_pct)
        if bid_ask_pct <= 0:
            return None
        half_spread_bps = Decimal(str(bid_ask_pct)) * Decimal(50)
        return half_spread_bps * self._config.slippage.worst_case_spread_factor

    def _fill(
        self,
        mid: Price,
        side: Literal["buy", "sell"],
        exchange: Exchange,
        symbol: Symbol,
        at: datetime,
        notional: Decimal = Decimal(0),
    ) -> tuple[Price, Decimal]:
        """Apply slippage to one leg's fill, sourcing the bps from the measured book when a book-based
        model is active (else the flat model).
        """
        cfg = self._config.slippage
        override = None
        if cfg.enabled and cfg.model == "worst_case_spread":
            override = self._adverse_bps(symbol, exchange, at)
        elif cfg.enabled and cfg.model == "book_impact":
            override = self._book_impact_bps(symbol, exchange, at, notional)
        return _apply_slippage(mid, side, exchange, cfg, self._rng, override_bps=override)

    async def _accrue_funding(self, tick_start: datetime, current: datetime) -> None:
        """Discrete-settlement funding accrual with per-row intervals."""
        for pos in self._state.open_positions:
            if (
                pos.long_leg is None or pos.short_leg is None
            ):  # pragma: no cover - open positions always have both legs
                continue

            window_start = max(pos.opened_at, tick_start) if pos.opened_at else tick_start

            for leg_exch, leg in [
                (pos.pair.long_exchange, pos.long_leg),
                (pos.pair.short_exchange, pos.short_leg),
            ]:
                # Generate 1h candidate grid, validate each against per-row interval
                for st in _settlement_times(window_start, current, 1):
                    iv = self._spread_cache.interval_at_time(
                        symbol=pos.symbol,
                        exchange=leg_exch,
                        at=st,
                    )
                    # Check if this hour is a valid settlement for the current interval
                    if st.hour % iv != 0:  # pragma: no cover - non-settlement hour for this leg's interval
                        continue
                    leg_rate = self._spread_cache.rate_at_time(
                        symbol=pos.symbol,
                        exchange=leg_exch,
                        at=st,
                    )
                    if leg_rate is None:  # pragma: no cover - settlement times only fall where rates exist
                        continue
                    # The venue settles at the MARK of the settlement instant,
                    # not at the leg's entry. Same no-lookahead source the
                    # liquidation check uses; entry price only when no mark
                    # exists within tolerance.
                    mark = self._prices.get_price(symbol=pos.symbol, exchange=leg_exch, at=st)
                    mark_value = mark.value if mark is not None else leg.price.value
                    payment = -leg.quantity.value * mark_value * leg_rate * Decimal(iv)
                    if payment != 0:  # pragma: no branch - non-zero rate * qty * price is always non-zero
                        pos.accrue_funding(exchange=leg_exch.name, amount=Money(payment), occurred_at=st)
                        pos.pull_events()
                        # Mirror live's ledger semantics for the exit policy's
                        # settlement-phase gate: live stamps `recorded_at` only
                        # when a leg's cumulative funding moves, so record the
                        # instant here on the same condition. Without this the
                        # backtester and the bot disagree on when the bleeding
                        # branch may fire.
                        self._last_settlement.setdefault(pos.id.value, {})[leg_exch.name] = st

    def _check_liquidations(self, now: datetime) -> None:
        """Per-leg isolated margin liquidation check via LiquidationPolicy."""
        from bot.domain.entities.position_types import ExitReason

        state = self._state

        for pos in list(state.open_positions):
            if (
                pos.long_leg is None or pos.short_leg is None
            ):  # pragma: no cover - open positions always have both legs
                continue

            cooldown_until = self._cooldowns.get(str(pos.symbol))
            if (
                cooldown_until and now < cooldown_until
            ):  # pragma: no cover - liq cooldown is set on liq exit, then the position is gone
                continue

            long_price_now = self._prices.get_price(
                symbol=pos.symbol,
                exchange=pos.pair.long_exchange,
                at=now,
            )
            short_price_now = self._prices.get_price(
                symbol=pos.symbol,
                exchange=pos.pair.short_exchange,
                at=now,
            )
            if not long_price_now or not short_price_now:  # pragma: no cover - prices present for any open position
                continue

            qty_abs = pos.long_leg.quantity.abs
            status = self._liq_policy.evaluate(
                long_entry=pos.long_leg.price.value,
                short_entry=pos.short_leg.price.value,
                long_price_now=long_price_now.value,
                short_price_now=short_price_now.value,
                qty_abs=qty_abs,
            )

            if not status.is_any_liquidated:
                continue

            # Liquidated leg exits at its liquidation price (loss == initial
            # margin minus maintenance buffer). Surviving leg's exit depends on
            # the phantom-guard: in real life the hedge breaks at the
            # liquidation moment and the surviving leg is closed under chaotic
            # conditions (slippage, empty book, ADL), so its mark-to-market
            # gain on the spike is not realisable.
            if status.liquidated_side == "long":
                long_exit = Price(status.long_leg.liquidation_price)
                if self._config.phantom_liquidation_zero_surviving_leg:
                    short_exit = pos.short_leg.price
                else:
                    short_exit = short_price_now
            else:
                short_exit = Price(status.short_leg.liquidation_price)
                if self._config.phantom_liquidation_zero_surviving_leg:
                    long_exit = pos.long_leg.price
                else:
                    long_exit = long_price_now

            hold_h = pos.hold_duration_hours(now=now) if pos.opened_at else 0
            logger.warning(
                "LIQUIDATION",
                symbol=str(pos.symbol),
                leg=status.liquidated_side,
                now=now.isoformat(),
                hold_hours=f"{hold_h:.1f}",
                long_entry=str(pos.long_leg.price.value),
                long_exit=str(long_exit.value),
                long_margin=f"{status.long_leg.initial_margin:.2f}",
                short_entry=str(pos.short_leg.price.value),
                short_exit=str(short_exit.value),
                short_margin=f"{status.short_leg.initial_margin:.2f}",
                funding=str(pos.funding_received.amount),
                leverage=str(self._liq_policy.leverage),
            )

            exit_fees = _compute_fees(
                qty_abs,
                long_exit,
                short_exit,
                self._get_fees,
                pos.pair,
            )
            # Hedge-break penalty: surviving-leg slippage during emergency close
            # under chaotic post-liquidation conditions, modelled as flat % of
            # notional added to exit fees. Notional uses the long-leg entry
            # price, which is invariant under the surviving-leg exit choice.
            hedge_break_penalty = qty_abs * pos.long_leg.price.value * self._config.liquidation_hedge_break_pct
            exit_fees = exit_fees + hedge_break_penalty
            state.close_position(
                pos,
                long_exit_price=long_exit,
                short_exit_price=short_exit,
                reason=ExitReason.LIQUIDATED,
                exit_fees=exit_fees,
                ignore_basis_pnl=self._config.ignore_basis_pnl,
                now=now,
            )

            self._cooldowns[str(pos.symbol)] = now + timedelta(hours=4)

    def _scan_and_score(self, all_symbols: list[Symbol], now: datetime) -> list:
        """Rate pre-filter + price fetch + scoring."""
        config = self._config

        # Cheap rate filter
        survivors: list[tuple[Symbol, ExchangePair, FastRateStats]] = []
        for sym in all_symbols:
            for pair in config.exchange_pairs:
                rs = self._spread_cache.query(symbol=sym, pair=pair, now=now)
                if rs is None:
                    continue
                if rs.data_hours < self._min_data_hours:
                    continue
                if (
                    rs.avg_spread_apr_3d.fraction < self._min_apr_3d
                ):  # pragma: no cover - survivor pre-filter; RateStats math is domain-tested
                    continue
                if (
                    rs.stability_3d.fraction < self._min_stability_3d
                ):  # pragma: no cover - survivor pre-filter; RateStats math is domain-tested
                    continue
                survivors.append((sym, pair, rs))

        # Prices + PairStats
        pair_stats_list: list[PairStats] = []
        stale_cfg = config.stale_filter
        stale_skipped = 0
        for sym, pair, rs in survivors:
            long_price = self._prices.get_price(symbol=sym, exchange=pair.long_exchange, at=now)
            short_price = self._prices.get_price(symbol=sym, exchange=pair.short_exchange, at=now)
            if not long_price or not short_price:  # pragma: no cover - survivors come from price-bearing symbols
                continue
            if stale_cfg.enabled and (
                self._prices.is_stale(
                    symbol=sym,
                    exchange=pair.long_exchange,
                    at=now,
                    min_freeze_hours=stale_cfg.min_freeze_hours,
                    lookback_hours=stale_cfg.lookback_hours,
                )
                or self._prices.is_stale(
                    symbol=sym,
                    exchange=pair.short_exchange,
                    at=now,
                    min_freeze_hours=stale_cfg.min_freeze_hours,
                    lookback_hours=stale_cfg.lookback_hours,
                )
            ):
                stale_skipped += 1
                continue
            br_cap = config.max_basis_range_24h_pct
            if br_cap is not None:
                br = self._prices.basis_range_24h_pct(
                    symbol=sym,
                    long_exchange=pair.long_exchange,
                    short_exchange=pair.short_exchange,
                    at=now,
                )
                if br is not None and br > br_cap:  # pragma: no cover - basis-range cap drop; threshold compare
                    self._basis_range_skipped_total += 1
                    continue
            fa_cap = config.max_abs_funding_accel_12h
            if fa_cap is not None:
                accel_long = self._spread_cache.funding_accel_12h(
                    symbol=sym,
                    exchange=pair.long_exchange,
                    at=now,
                )
                accel_short = self._spread_cache.funding_accel_12h(
                    symbol=sym,
                    exchange=pair.short_exchange,
                    at=now,
                )
                worst_abs = max(
                    abs(accel_long) if accel_long is not None else Decimal(0),
                    abs(accel_short) if accel_short is not None else Decimal(0),
                )
                if worst_abs > fa_cap:  # pragma: no cover - funding-accel cap drop; threshold compare
                    self._funding_accel_skipped_total += 1
                    continue
            if config.liquidity_gating_enabled:
                long_liq = self._liquidity.snapshot_at(symbol=sym, exchange=pair.long_exchange, at=now)
                short_liq = self._liquidity.snapshot_at(symbol=sym, exchange=pair.short_exchange, at=now)
                if not passes_liquidity(
                    long_snapshot=long_liq,
                    short_snapshot=short_liq,
                    position_usd=float(config.position_size_usd),
                    min_oi_multiple=config.liquidity_min_oi_multiple,
                    min_depth_ratio=config.liquidity_min_depth_ratio,
                    max_bid_ask_pct=config.liquidity_max_bid_ask_pct,
                    long_spread_hard_cap=config.liquidity_long_spread_hard_cap,
                    short_spread_hard_cap=config.liquidity_short_spread_hard_cap,
                    dataset_available=not self._liquidity.is_empty(),
                    refuse_unmeasured=config.liquidity_refuse_unmeasured,
                ):
                    self._liquidity_skipped_total += 1
                    continue
            long_iv = self._spread_cache.interval_at_time(symbol=sym, exchange=pair.long_exchange, at=now)
            short_iv = self._spread_cache.interval_at_time(symbol=sym, exchange=pair.short_exchange, at=now)
            pair_stats_list.append(
                _make_pair_stats(
                    sym,
                    pair,
                    rs,
                    long_price,
                    short_price,
                    pessimistic_basis=config.pessimistic_basis_enabled,
                    long_cost_bps=self._scoring_crossing_bps(sym, pair.long_exchange, now),
                    short_cost_bps=self._scoring_crossing_bps(sym, pair.short_exchange, now),
                    long_interval_h=long_iv,
                    short_interval_h=short_iv,
                )
            )
        if stale_skipped:
            self._stale_skipped_total += stale_skipped

        filtered = self._filter.apply(pair_stats_list)
        scored = [
            self._scorer.score(
                s,
                long_fees=self._get_fees(s.pair.long_exchange),
                short_fees=self._get_fees(s.pair.short_exchange),
                notional_usd=config.position_size_usd,
            )
            for s in filtered
        ]
        if config.ranking_model is not None:
            scored.sort(key=self._model_rank, reverse=True)
        else:
            scored.sort(key=lambda o: o.score.fraction, reverse=True)
        return scored

    def _model_rank(self, opp: ScoredOpportunity) -> float:
        """Predicted realised net PnL for one candidate, used only as a sort key. Slippage bps come
        from the same table the fill model charges, so the cost feature the model was fitted on is
        the cost the run actually pays.
        """
        model = self._config.ranking_model
        assert model is not None  # guarded by the caller
        bps = self._config.slippage.bps_by_exchange
        values = feature_values(
            opp.stats,
            long_taker=self._get_fees(opp.pair.long_exchange).taker.fraction,
            short_taker=self._get_fees(opp.pair.short_exchange).taker.fraction,
            long_slippage_bps=bps.get(opp.pair.long_exchange.name, _UNCALIBRATED_SLIPPAGE_BPS),
            short_slippage_bps=bps.get(opp.pair.short_exchange.name, _UNCALIBRATED_SLIPPAGE_BPS),
        )
        return model.predict(values)

    def _evaluate_exits(self, scored: list, now: datetime) -> None:
        """Evaluate and close positions that should exit."""
        config = self._config
        state = self._state

        for pos in list(state.open_positions):
            pos_stats = _build_position_stats(
                pos_symbol=pos.symbol,
                pos_pair=pos.pair,
                spread_cache=self._spread_cache,
                prices=self._prices,
                now=now,
            )
            unrealized = Money.zero()
            margin_status = None
            if (
                pos_stats and pos.long_leg and pos.short_leg
            ):  # pragma: no cover - open positions always resolve pos_stats + legs
                long_pnl = (pos_stats.long_price.value - pos.long_leg.price.value) * pos.long_leg.quantity.abs
                short_pnl = (pos.short_leg.price.value - pos_stats.short_price.value) * pos.short_leg.quantity.abs
                unrealized = Money(long_pnl + short_pnl) + pos.funding_received
                # Per-leg margin for the pre-liq exit branch.
                margin_status = self._liq_policy.evaluate(
                    long_entry=pos.long_leg.price.value,
                    short_entry=pos.short_leg.price.value,
                    long_price_now=pos_stats.long_price.value,
                    short_price_now=pos_stats.short_price.value,
                    qty_abs=pos.long_leg.quantity.abs,
                )

            tick = ExitTick(
                position=pos,
                unrealized_pnl=unrealized,
                current_stats=pos_stats,
                alternatives=tuple(scored),
                now=now,
                position_size_usd=config.position_size_usd,
                inversion_started_at=state.get_watermark(pos.id.value),
                margin_status=margin_status,
                last_funding_settlement=self._last_settlement.get(pos.id.value),
            )
            decision = self._exit_policy.evaluate(tick)
            state.set_watermark(pos.id.value, decision.new_inversion_watermark)

            # Debug logging for watched symbols
            if self._is_debug(pos.symbol):
                hold_h = pos.hold_duration_hours(now=now) if pos.opened_at else 0
                logger.info(
                    "DEBUG_EXIT_EVAL",
                    symbol=str(pos.symbol),
                    now=now.isoformat(),
                    hold_hours=f"{hold_h:.1f}",
                    should_exit=decision.should_exit,
                    reason=decision.reason.value if decision.reason else "-",
                    funding=str(pos.funding_received.amount),
                    unrealized_pnl=str(unrealized.amount),
                    spread_decay_4h=str(pos_stats.spread_decay_4h.fraction) if pos_stats else "N/A",
                    avg_apr_3d=str(pos_stats.avg_spread_apr_3d.as_percent) if pos_stats else "N/A",
                    stability_3d=str(pos_stats.stability_3d.fraction) if pos_stats else "N/A",
                    current_spread_hourly=str(pos_stats.current_spread.hourly) if pos_stats else "N/A",
                    inversion_watermark=str(state.get_watermark(pos.id.value)),
                    # The opp_cost exit branch is decided by this list - it was
                    # the one input DEBUG_EXIT_EVAL did not log, and it is
                    # where the ESPORTS bt-vs-live exit divergence lived same
                    # policy, different alternatives.
                    branch=decision.branch,
                    n_alternatives=len(scored),
                    best_alt=(f"{scored[0].symbol}:{scored[0].score.fraction:.3f}" if scored else "none"),
                )

            if decision.should_exit:
                assert pos.long_leg is not None and pos.short_leg is not None
                assert decision.reason is not None
                # Fill-lag: the decision used prices at `now`, but the close
                # fills at the next observable price `exit_fill_lag_hours`
                # later - removes the look-ahead where take_profit closed at
                # the same snapshot that triggered it. See BacktestConfig.
                fill_at = now + timedelta(hours=float(config.exit_fill_lag_hours))
                long_exit_mid = (
                    self._prices.get_price(symbol=pos.symbol, exchange=pos.pair.long_exchange, at=fill_at)
                    or pos.long_leg.price
                )
                short_exit_mid = (
                    self._prices.get_price(symbol=pos.symbol, exchange=pos.pair.short_exchange, at=fill_at)
                    or pos.short_leg.price
                )
                # Closing inverts sides: long position is flattened by selling,
                # short by buying back.
                close_notional = pos.long_leg.quantity.abs * long_exit_mid.value
                long_exit, long_exit_bps = self._fill(
                    long_exit_mid, "sell", pos.pair.long_exchange, pos.symbol, fill_at, notional=close_notional
                )
                short_exit, short_exit_bps = self._fill(
                    short_exit_mid, "buy", pos.pair.short_exchange, pos.symbol, fill_at, notional=close_notional
                )
                self._log_fill(
                    phase="close",
                    symbol=pos.symbol,
                    exchange=pos.pair.long_exchange,
                    side="sell",
                    mid=long_exit_mid,
                    fill=long_exit,
                    bps=long_exit_bps,
                    notional=close_notional,
                )
                self._log_fill(
                    phase="close",
                    symbol=pos.symbol,
                    exchange=pos.pair.short_exchange,
                    side="buy",
                    mid=short_exit_mid,
                    fill=short_exit,
                    bps=short_exit_bps,
                    notional=close_notional,
                )
                exit_fees = _compute_fees(
                    pos.long_leg.quantity.abs,
                    long_exit,
                    short_exit,
                    self._get_fees,
                    pos.pair,
                )
                state.close_position(
                    pos,
                    long_exit_price=long_exit,
                    short_exit_price=short_exit,
                    reason=decision.reason,
                    exit_fees=exit_fees,
                    ignore_basis_pnl=config.ignore_basis_pnl,
                    now=now,
                    branch=decision.branch,
                )

                # Symbol cooldown after normal exit (parity with live bot)
                cd_hours = config.cooldown_same_symbol_hours
                if cd_hours > 0:  # pragma: no cover - cooldown is configured (>0) on every real run
                    self._cooldowns[str(pos.symbol)] = now + timedelta(hours=float(cd_hours))

                if self._is_debug(pos.symbol):  # pragma: no cover - debug-symbol tracing, off in tests
                    hold_h = pos.hold_duration_hours(now=now) if pos.opened_at else 0
                    logger.info(
                        "DEBUG_POSITION_CLOSED",
                        symbol=str(pos.symbol),
                        now=now.isoformat(),
                        reason=decision.reason.value,
                        hold_hours=f"{hold_h:.1f}",
                        funding=str(pos.funding_received.amount),
                        long_entry=str(pos.long_leg.price.value),
                        long_exit=str(long_exit.value),
                        short_entry=str(pos.short_leg.price.value),
                        short_exit=str(short_exit.value),
                        exit_fees=str(exit_fees),
                    )

    def _open_positions(self, scored: list, now: datetime) -> None:
        """Open new positions from top-scored candidates."""
        config = self._config
        state = self._state
        slots = config.max_positions - state.open_count
        open_syms = state.open_symbols()

        # Count positions per exchange for max_per_exchange check
        exchange_counts: dict[str, int] = {}
        for p in state.open_positions:
            for exch_name in (p.pair.long_exchange.name, p.pair.short_exchange.name):
                exchange_counts[exch_name] = exchange_counts.get(exch_name, 0) + 1

        for opp in scored:
            if slots <= 0:
                break
            if opp.symbol in open_syms:
                continue
            # Skip symbols in cooldown (liquidation or normal exit)
            cooldown_until = self._cooldowns.get(str(opp.symbol))
            if cooldown_until and now < cooldown_until:
                continue
            if opp.score.fraction < config.min_entry_score:
                continue

            # Where in the funding window this entry lands. Recorded on every
            # run; only gated when the counterfactual knobs are set.
            long_iv = self._spread_cache.interval_at_time(symbol=opp.symbol, exchange=opp.pair.long_exchange, at=now)
            short_iv = self._spread_cache.interval_at_time(symbol=opp.symbol, exchange=opp.pair.short_exchange, at=now)
            entry_phase = EntryPhase(
                long_interval_h=long_iv,
                short_interval_h=short_iv,
                long_to_settle_h=hours_to_next_settlement(now, long_iv),
                short_to_settle_h=hours_to_next_settlement(now, short_iv),
            )
            to_settle = entry_phase.to_settle_h(config.entry_phase_leg)
            if (config.entry_phase_max_hours is not None and to_settle > config.entry_phase_max_hours) or (
                config.entry_phase_min_hours is not None and to_settle < config.entry_phase_min_hours
            ):
                self._entry_phase_skipped_total += 1
                continue

            # Volatility-adjusted sizing: linear ramp on basis_range_24h_pct.
            # Single-sourced with the live tick orchestrator (hard review #4).
            _br_start = config.basis_range_size_start_pct
            _br_end = config.basis_range_size_end_pct
            _br = None
            if _br_start is not None and _br_end is not None and _br_end > _br_start:
                _br = self._prices.basis_range_24h_pct(
                    symbol=opp.symbol,
                    long_exchange=opp.pair.long_exchange,
                    short_exchange=opp.pair.short_exchange,
                    at=now,
                )
            size_mult = basis_range_size_multiplier(basis_range=_br, start=_br_start, end=_br_end)
            if (
                size_mult <= 0
            ):  # pragma: no cover - ramp returns 0 only for basis_range>=end; the ramp is unit-tested in bot.domain.services.sizing
                continue
            effective_size = config.position_size_usd * size_mult

            # Max positions per exchange (parity with live bot)
            long_exch = opp.pair.long_exchange.name
            short_exch = opp.pair.short_exchange.name
            if exchange_counts.get(long_exch, 0) >= config.max_per_exchange:
                continue
            if (
                exchange_counts.get(short_exch, 0) >= config.max_per_exchange
            ):  # pragma: no cover - long-leg cap fires first on shared-exchange pairs
                continue

            # Min live spread check (parity with EntryValidator)
            if (  # pragma: no cover - min-live-spread gate; threshold compare on current_spread
                opp.stats.current_spread is not None
                and opp.stats.current_spread.hourly < config.min_live_spread_hourly
            ):
                continue

            long_mid = self._prices.get_price(symbol=opp.symbol, exchange=opp.pair.long_exchange, at=now)
            short_mid = self._prices.get_price(symbol=opp.symbol, exchange=opp.pair.short_exchange, at=now)
            if not long_mid or not short_mid:  # pragma: no cover - scored opportunities always have current prices
                continue

            mid = (long_mid.value + short_mid.value) / Decimal(2)
            if mid > 0:  # pragma: no branch - mid of two positive prices is always positive
                divergence = abs(long_mid.value - short_mid.value) / mid
                if divergence > _MAX_ENTRY_BASIS_DIVERGENCE:
                    continue

            # Apply slippage on the snapshot before computing qty / fees. Long
            # leg buys (pays ask), short leg sells (hits bid). qty is sized off
            # the *fill* price so notional matches what actually clears the
            # book.
            long_price, long_bps = self._fill(
                long_mid, "buy", opp.pair.long_exchange, opp.symbol, now, notional=effective_size
            )
            short_price, short_bps = self._fill(
                short_mid, "sell", opp.pair.short_exchange, opp.symbol, now, notional=effective_size
            )
            self._log_fill(
                phase="open",
                symbol=opp.symbol,
                exchange=opp.pair.long_exchange,
                side="buy",
                mid=long_mid,
                fill=long_price,
                bps=long_bps,
                notional=effective_size,
            )
            self._log_fill(
                phase="open",
                symbol=opp.symbol,
                exchange=opp.pair.short_exchange,
                side="sell",
                mid=short_mid,
                fill=short_price,
                bps=short_bps,
                notional=effective_size,
            )

            entry_qty = Quantity(effective_size / long_price.value)
            entry_fees = _compute_fees(
                entry_qty.value,
                long_price,
                short_price,
                self._get_fees,
                opp.pair,
            )

            state.open_position(
                symbol=opp.symbol,
                pair=opp.pair,
                long_price=long_price,
                short_price=short_price,
                quantity=entry_qty,
                entry_score=opp.score.fraction,
                entry_apr=opp.stats.avg_spread_apr_3d.as_percent,
                entry_fees=entry_fees,
                now=now,
                entry_phase=entry_phase,
            )

            # Debug logging for watched symbols
            if self._is_debug(opp.symbol):
                logger.info(
                    "DEBUG_POSITION_OPENED",
                    symbol=str(opp.symbol),
                    now=now.isoformat(),
                    pair=f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                    score=f"{opp.score.fraction:.4f}",
                    entry_apr_3d=f"{opp.stats.avg_spread_apr_3d.as_percent:.0f}%",
                    stability_3d=f"{opp.stats.stability_3d.fraction:.3f}",
                    spread_decay_4h=f"{opp.stats.spread_decay_4h.fraction:.3f}",
                    long_price=str(long_price.value),
                    short_price=str(short_price.value),
                    basis_pct=f"{float(divergence) * 100:.2f}%",
                    qty=str(entry_qty.value),
                )

            slots -= 1
            open_syms.add(opp.symbol)
            exchange_counts[long_exch] = exchange_counts.get(long_exch, 0) + 1
            exchange_counts[short_exch] = exchange_counts.get(short_exch, 0) + 1

    # Close remaining at end

    def _close_remaining(self) -> None:
        from bot.domain.entities.position_types import ExitReason

        config = self._config
        state = self._state

        for pos in list(state.open_positions):
            if (
                pos.long_leg is None or pos.short_leg is None
            ):  # pragma: no cover - open positions always have both legs
                continue
            long_exit_mid = (
                self._prices.get_price(symbol=pos.symbol, exchange=pos.pair.long_exchange, at=config.end)
                or pos.long_leg.price
            )
            short_exit_mid = (
                self._prices.get_price(symbol=pos.symbol, exchange=pos.pair.short_exchange, at=config.end)
                or pos.short_leg.price
            )
            close_notional = pos.long_leg.quantity.abs * long_exit_mid.value
            long_exit, long_exit_bps = self._fill(
                long_exit_mid, "sell", pos.pair.long_exchange, pos.symbol, config.end, notional=close_notional
            )
            short_exit, short_exit_bps = self._fill(
                short_exit_mid, "buy", pos.pair.short_exchange, pos.symbol, config.end, notional=close_notional
            )
            self._log_fill(
                phase="close_remaining",
                symbol=pos.symbol,
                exchange=pos.pair.long_exchange,
                side="sell",
                mid=long_exit_mid,
                fill=long_exit,
                bps=long_exit_bps,
                notional=close_notional,
            )
            self._log_fill(
                phase="close_remaining",
                symbol=pos.symbol,
                exchange=pos.pair.short_exchange,
                side="buy",
                mid=short_exit_mid,
                fill=short_exit,
                bps=short_exit_bps,
                notional=close_notional,
            )
            exit_fees = _compute_fees(
                pos.long_leg.quantity.abs,
                long_exit,
                short_exit,
                self._get_fees,
                pos.pair,
            )
            state.close_position(
                pos,
                long_exit_price=long_exit,
                short_exit_price=short_exit,
                reason=ExitReason.MAX_HOLD_EXCEEDED,
                exit_fees=exit_fees,
                ignore_basis_pnl=config.ignore_basis_pnl,
                now=config.end,
            )

    # Fee helper

    def _get_fees(self, exchange: Exchange) -> FeeSchedule:
        name = exchange.name.lower()
        taker = self._config.fee_overrides.get(
            exchange.name,
            _DEFAULT_TAKER_FEES.get(name, Decimal("0.0005")),
        )
        return FeeSchedule(maker=FeeRate(taker), taker=FeeRate(taker))

    def _log_fill(
        self,
        *,
        phase: str,
        symbol: Symbol,
        exchange: Exchange,
        side: Literal["buy", "sell"],
        mid: Price,
        fill: Price,
        bps: Decimal,
        notional: Decimal,
    ) -> None:
        """Per-fill diagnostic, gated on --debug SYMBOL."""
        if not self._is_debug(symbol):
            return
        cost_usd = notional * (bps / _BPS_DIVISOR)
        logger.info(
            "DEBUG_FILL",
            phase=phase,
            symbol=str(symbol),
            exchange=exchange.name,
            side=side,
            mid_price=str(mid.value),
            slippage_bps=str(bps),
            fill_price=str(fill.value),
            notional_usd=str(notional),
            cost_usd=f"{cost_usd:.4f}",
        )


# Pure helpers


def _make_pair_stats(
    sym: Symbol,
    pair: ExchangePair,
    rs: FastRateStats,
    long_price: Price,
    short_price: Price,
    pessimistic_basis: bool = False,
    long_cost_bps: Decimal = Decimal(0),
    short_cost_bps: Decimal = Decimal(0),
    long_interval_h: int = 1,
    short_interval_h: int = 1,
) -> PairStats:
    # FundingRate stores `raw` (per-interval) and derives `.hourly = raw/iv`.
    # rs.latest_*_hourly is already normalised to hourly, so to round-trip the
    # same hourly through a FundingRate with the native interval we must store
    # raw = hourly * iv.
    long_rate = FundingRate(rs.latest_long_hourly * Decimal(long_interval_h), long_interval_h)
    short_rate = FundingRate(rs.latest_short_hourly * Decimal(short_interval_h), short_interval_h)
    spread = Spread(long_rate=long_rate, short_rate=short_rate)

    mid = (long_price.value + short_price.value) / Decimal(2)
    if pessimistic_basis and mid > 0:
        # R1: long leg buys (pays ask = mid + crossing on long venue), short
        # leg sells (hits bid = mid - crossing on short venue). Bps ->
        long_hs = long_cost_bps / Decimal(10000)
        short_hs = short_cost_bps / Decimal(10000)
        long_ask = long_price.value * (Decimal(1) + long_hs)
        short_bid = short_price.value * (Decimal(1) - short_hs)
        basis = (short_bid - long_ask) / mid
    else:
        basis = (short_price.value - long_price.value) / mid if mid > 0 else Decimal(0)
    clipped = max(Decimal("-0.05"), min(Decimal("0.05"), basis))

    return PairStats(
        symbol=sym,
        pair=pair,
        current_spread=spread,
        long_price=long_price,
        short_price=short_price,
        avg_spread_apr_3d=rs.avg_spread_apr_3d,
        avg_spread_apr_7d=rs.avg_spread_apr_7d,
        stability_3d=rs.stability_3d,
        stability_7d=rs.stability_7d,
        streak_hours=rs.streak_hours,
        max_negative_streak_h=rs.max_negative_streak_h,
        spread_decay_4h=rs.spread_decay_4h,
        total_samples=rs.total_samples,
        data_hours=rs.data_hours,
        entry_basis=SlippagePct(clipped),
        liquidity_score=Ratio.one(),
        long_crossing_bps=long_cost_bps,
        short_crossing_bps=short_cost_bps,
    )


def _build_position_stats(
    *,
    pos_symbol: Symbol,
    pos_pair: ExchangePair,
    spread_cache: PrecomputedSpreads,
    prices: HistoricalPrices,
    now: datetime,
) -> PairStats | None:
    rs = spread_cache.query(symbol=pos_symbol, pair=pos_pair, now=now)
    if rs is None:  # pragma: no cover - an open position always has cached rate stats
        return None
    long_price = prices.get_price(symbol=pos_symbol, exchange=pos_pair.long_exchange, at=now)
    short_price = prices.get_price(symbol=pos_symbol, exchange=pos_pair.short_exchange, at=now)
    if not long_price or not short_price:  # pragma: no cover - an open position always has prices
        return None
    long_iv = spread_cache.interval_at_time(symbol=pos_symbol, exchange=pos_pair.long_exchange, at=now)
    short_iv = spread_cache.interval_at_time(symbol=pos_symbol, exchange=pos_pair.short_exchange, at=now)
    return _make_pair_stats(
        pos_symbol,
        pos_pair,
        rs,
        long_price,
        short_price,
        long_interval_h=long_iv,
        short_interval_h=short_iv,
    )


_BPS_DIVISOR = Decimal("10000")


def _lognormal_params(mean: float, stddev: float) -> tuple[float, float]:
    """Moment-match a lognormal so the resulting distribution has the given mean and stddev (not the
    underlying normal's mu/sigma).
    """
    if mean <= 0:
        return 0.0, 0.0
    cv_sq = (stddev / mean) ** 2 if stddev > 0 else 0.0
    sigma_sq = math.log(1.0 + cv_sq)
    mu = math.log(mean) - sigma_sq / 2.0
    return mu, math.sqrt(sigma_sq)


def _resolve_bps(exchange: Exchange, cfg: SlippageConfig, rng: random.Random | None) -> Decimal:
    """Pick the bps for this fill according to the model."""
    if cfg.model == "sampled" and rng is not None:
        params = cfg.params_by_exchange.get(exchange.name)
        if params is None:
            return _UNCALIBRATED_SLIPPAGE_BPS
        mu, sigma = _lognormal_params(float(params.mean_bps), float(params.stddev_bps))
        if sigma == 0.0:
            # Degenerate (stddev=0) - return mean as a constant draw.
            return params.mean_bps
        sample = rng.lognormvariate(mu, sigma)
        return Decimal(str(max(0.0, sample)))
    # "flat" and "liquidity_aware" (until depth ingestion lands) both use the
    # static bps_by_exchange table.
    return cfg.bps_by_exchange.get(exchange.name, _UNCALIBRATED_SLIPPAGE_BPS)


def _apply_slippage(
    price: Price,
    side: Literal["buy", "sell"],
    exchange: Exchange,
    cfg: SlippageConfig,
    rng: random.Random | None = None,
    override_bps: Decimal | None = None,
) -> tuple[Price, Decimal]:
    """Adjust a snapshot mid price for the cost of crossing the book."""
    if not cfg.enabled:
        return price, Decimal(0)
    bps = override_bps if override_bps is not None else _resolve_bps(exchange, cfg, rng)
    if bps <= 0:
        return price, Decimal(0)
    factor = bps / _BPS_DIVISOR
    adjusted = price.value * (Decimal(1) + factor) if side == "buy" else price.value * (Decimal(1) - factor)
    return Price(adjusted), bps


def _compute_fees(
    qty: Decimal,
    long_price: Price,
    short_price: Price,
    get_fees: Callable[[Exchange], FeeSchedule],
    pair: ExchangePair,
) -> Decimal:
    long_notional = long_price.value * qty
    short_notional = short_price.value * qty
    return (
        long_notional * get_fees(pair.long_exchange).taker.fraction
        + short_notional * get_fees(pair.short_exchange).taker.fraction
    )


def _settlement_times(start: datetime, end: datetime, interval_h: int) -> list[datetime]:
    """UTC-aligned settlement times T in (start, end]. Must stay identical to DryRunFundingSimulator
    for backtest/live parity.
    """
    if interval_h <= 0:
        return []
    anchor = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    out: list[datetime] = []
    t = anchor
    step = timedelta(hours=interval_h)
    while t <= end:
        if t > start:
            out.append(t)
        t += step
    return out
