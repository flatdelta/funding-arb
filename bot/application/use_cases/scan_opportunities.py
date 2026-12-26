"""Two-phase scan to avoid fetching quotes for thousands of symbols."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.liquidity_checker import LiquidityChecker
from bot.application.ports.market_stability import MarketStabilityChecker
from bot.application.ports.pending_delistings import PendingDelistings
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.ports.tradability_checker import TradabilityChecker
from bot.application.ports.volatility_checker import VolatilityChecker
from bot.application.services.pair_stats_query import assemble_pair_stats, latest_rate
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.pair_stats import PairStats
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import FilterConfig
from bot.domain.services.entry_cost import BOOK_IMPACT, book_impact_bps
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.rate_persistence import (
    RatePersistenceService,
    RateStatistics,
)
from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol
from shared.log_fields import one_field


logger = get_logger()

_LOOKBACK_DAYS = 7


@dataclass(frozen=True, slots=True)
class ScanRequest:
    symbols: tuple[Symbol, ...]
    exchange_pairs: tuple[ExchangePair, ...]
    notional_usd: Decimal
    notional_qty: Quantity


@dataclass(frozen=True, slots=True)
class ScanResult:
    ranked: tuple[ScoredOpportunity, ...]
    filtered_count: int
    considered_count: int
    coins: int = 0
    venue_pairs: int = 0
    # Combinations left out, by the first check that failed.
    dropped: Mapping[str, int] = field(default_factory=dict)


def _by_reason(*stages: Mapping[str, int]) -> dict[str, int]:
    """One count per reason, whichever leg or stage it was found on."""
    total: Counter[str] = Counter()
    for stage in stages:
        for name, count in stage.items():
            total[name.removesuffix("_long").removesuffix("_short")] += count
    return {name: count for name, count in total.items() if count}


class _AlwaysStable:
    """Null object for the venue-collapse guard - see ctor comment."""

    def is_unstable(self, exchange: Exchange) -> bool:
        return False


_ALWAYS_STABLE = _AlwaysStable()


class _NoPendingDelistings:
    """Null object for the announcements guard - see ctor comment."""

    def blocks(self, symbol: Symbol, exchange: Exchange) -> bool:
        return False


_NO_PENDING_DELISTINGS = _NoPendingDelistings()


# Intermediate result from phase 1


@dataclass(frozen=True, slots=True)
class _RateCandidate:
    """Survived rate pre-filter. Carries data needed for phase 2."""

    symbol: Symbol
    pair: ExchangePair
    rate_stats: RateStatistics
    long_series: object  # RateSeries
    short_series: object  # RateSeries


# Use case


class ScanOpportunitiesUseCase:
    def __init__(
        self,
        *,
        rates: RateRepository,
        gateways: Mapping[Exchange, ExchangeGateway],
        fees: FeeProvider,
        liquidity: LiquidityChecker,
        volatility: VolatilityChecker,
        clock: Clock,
        tradability: TradabilityChecker,
        symbol_filters: SymbolFiltersProvider,
        rate_service: RatePersistenceService,
        filter_service: OpportunityFilter,
        filter_config: FilterConfig,
        scorer: CompositeScorer,
        half_spread_bps_by_exchange: Mapping[Exchange, Decimal] | None = None,
        market_stability: MarketStabilityChecker | None = None,
        pending_delistings: PendingDelistings | None = None,
    ) -> None:
        self._rates = rates
        self._gateways = gateways
        self._fees = fees
        self._liquidity = liquidity
        self._volatility = volatility
        self._clock = clock
        self._tradability = tradability
        # Defense in depth alongside `_tradability`. CcxtTradabilityChecker
        # caches `market.active` hourly; SymbolFiltersProvider is the same
        # value object loaded for `_apply_symbol_filters` at order-construction
        # time.
        self._symbol_filters = symbol_filters
        self._rate_service = rate_service
        self._filter = filter_service
        self._filter_config = filter_config
        self._scorer = scorer
        self._half_spread_bps = half_spread_bps_by_exchange or {}
        # Venue-collapse guard: entry-only - pairs touching a venue whose
        # market list just collapsed are dropped in phase 1; the close path
        # never consults this. Null-object default keeps the guard out of the
        # backtester (no market-list feed exists there) and out of unit tests
        # that don't care.
        self._market_stability = market_stability if market_stability is not None else _ALWAYS_STABLE
        # Announcements guard: entry-only - a venue that has ANNOUNCED it is
        # removing the symbol must not receive a new leg, days before the
        # market list ever flips. Null-object default keeps it out of the
        # backtester and of tests that don't care, same deal as the
        # venue-collapse guard above.
        self._pending_delistings = pending_delistings if pending_delistings is not None else _NO_PENDING_DELISTINGS

    @property
    def filters(self) -> FilterConfig:
        return self._filter_config

    async def execute(self, request: ScanRequest) -> ScanResult:
        now = self._clock.now()

        # Auto-discover symbols from rate repo if none provided
        if request.symbols:
            symbols = request.symbols
        else:
            all_exchanges: set[Exchange] = set()
            for pair in request.exchange_pairs:
                all_exchanges.add(pair.long_exchange)
                all_exchanges.add(pair.short_exchange)
            discovered: set[Symbol] = set()
            for exch in all_exchanges:
                syms = await self._rates.list_symbols_for_exchange(exch)
                discovered.update(syms)
            symbols = tuple(discovered)
            logger.info("symbols_auto_discovered", count=len(symbols))

        request = ScanRequest(
            symbols=symbols,
            exchange_pairs=request.exchange_pairs,
            notional_usd=request.notional_usd,
            notional_qty=request.notional_qty,
        )

        candidates, rejects = await self._pre_filter_by_rates(request, now)
        logger.info(
            "scan_phase1_complete",
            total_combos=len(request.symbols) * len(request.exchange_pairs),
            candidates=len(candidates),
        )

        if not candidates:
            return ScanResult(
                ranked=(),
                filtered_count=0,
                considered_count=0,
                coins=len(request.symbols),
                venue_pairs=len(request.exchange_pairs),
                dropped=_by_reason(rejects),
            )

        tasks = [self._build_pair_stats_from_candidate(c, request, now) for c in candidates]
        raw_stats = await asyncio.gather(*tasks, return_exceptions=True)

        valid_stats: list[PairStats] = []
        for item in raw_stats:
            if isinstance(item, BaseException):  # pragma: no cover - per-candidate stats build error
                logger.debug("pair_stats_build_failed", error=repr(item))
                continue
            if item is None:  # pragma: no cover - per-candidate None guard
                continue

            valid_stats.append(item)

        considered = len(valid_stats)

        filtered, filter_rejects = self._filter.attribute(valid_stats)

        scored = [
            self._scorer.score(
                p,
                long_fees=self._fees.get_fees(p.pair.long_exchange),
                short_fees=self._fees.get_fees(p.pair.short_exchange),
                notional_usd=request.notional_usd,
            )
            for p in filtered
        ]
        scored.sort(key=lambda o: o.score.fraction, reverse=True)

        # Every scored candidate's expected value, cost by cost. Flat fields,
        # one line each - a candidate list is short (median 2 a tick).
        for opp in scored:
            logger.info(
                "candidate_ev",
                symbol=str(opp.symbol),
                pair=f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                score=f"{opp.score.fraction:.3f}",
                cost_model=self._filter_config.scoring_cost_model,
                long_crossing_bps=f"{opp.stats.long_crossing_bps:.2f}",
                short_crossing_bps=f"{opp.stats.short_crossing_bps:.2f}",
                breakeven_h=f"{opp.breakeven_hours:.1f}",
                horizon_h=f"{opp.ev_horizon_hours:.1f}",
                funding_usd=f"{opp.ev_funding_usd:.2f}",
                fees_usd=f"{opp.ev_fees_usd:.2f}",
                entry_usd=f"{opp.ev_entry_usd:.2f}",
                exit_usd=f"{opp.ev_exit_usd:.2f}",
                net_usd=f"{opp.ev_net_usd:.2f}",
            )

        logger.info(
            "scan_complete",
            considered=considered,
            filtered=considered - len(filtered),
            scored=len(scored),
        )

        return ScanResult(
            ranked=tuple(scored),
            filtered_count=considered - len(filtered),
            considered_count=considered,
            coins=len(request.symbols),
            venue_pairs=len(request.exchange_pairs),
            dropped=_by_reason(rejects, {"no_quote": len(candidates) - considered}, filter_rejects),
        )

    async def _pre_filter_by_rates(
        self,
        request: ScanRequest,
        now: datetime,
    ) -> tuple[list[_RateCandidate], dict[str, int]]:
        candidates: list[_RateCandidate] = []
        cfg = self._filter_config
        vol_cache: dict[Symbol, bool] = {}
        # Per-scan series cache. Each (sym, exchange) is fetched at most once,
        # vs once per pair-direction it participates in.
        series_cache: dict[tuple[Symbol, Exchange], RateSeries] = {}

        async def _cached_get_series(sym: Symbol, exch: Exchange) -> RateSeries:
            key = (sym, exch)
            if key not in series_cache:
                series_cache[key] = await self._rates.get_series(
                    symbol=sym,
                    exchange=exch,
                    until=now,
                    lookback_days=_LOOKBACK_DAYS,
                )
            return series_cache[key]

        # Phase1 attribution counters. The bot emits liquidity_check events
        # only for symbols that survived this pre-filter - symbols dropped
        # earlier leave no trace in logs.
        rejects = {
            "vol_blocking": 0,
            "gateway_missing_long": 0,
            "gateway_missing_short": 0,
            "market_list_unstable_long": 0,
            "market_list_unstable_short": 0,
            "tradability_long": 0,
            "tradability_short": 0,
            "pending_delisting_long": 0,
            "pending_delisting_short": 0,
            "filters_not_tradable_long": 0,
            "filters_not_tradable_short": 0,
            "no_rate_stats": 0,
            "low_avg_spread": 0,
            "low_stability": 0,
            "low_history": 0,
        }

        # Per-pair attribution. Tracks the funnel at three checkpoints per
        # (long_exchange, short_exchange) so we can see where specific pair
        # directions (e.g. lighter/binance) lose candidates.
        def _pair_key(p: ExchangePair) -> str:
            return f"{p.long_exchange}/{p.short_exchange}"

        per_pair: dict[str, dict[str, int]] = {
            _pair_key(p): {
                "tradable": 0,  # passed both is_tradable checks
                "rate_stats_ok": 0,  # had usable rate series
                "low_avg_spread": 0,  # rate-stats failed avg-APR floor
                "low_stability": 0,  # rate-stats failed stability floor
                "low_history": 0,  # rate-stats failed history-hours floor
                "passed": 0,  # added to candidates
            }
            for p in request.exchange_pairs
        }

        for i, sym in enumerate(request.symbols):
            # Cooperative yield: phase 1 is CPU-bound (numpy compute + cache
            # lookups) and none of its awaits genuinely suspend, so without
            # this the event loop starves for the whole phase - heartbeat,
            # margin monitor and notifier go silent for minutes.
            if i and i % 200 == 0:
                await asyncio.sleep(0)
            # Per-symbol volatility check (cached across pairs)
            if sym not in vol_cache:
                vol_cache[sym] = await self._volatility.check(symbol=sym)
            if not vol_cache[sym]:  # pragma: no cover - vol-blocking rejection branch
                rejects["vol_blocking"] += len(request.exchange_pairs)
                continue

            for pair in request.exchange_pairs:
                if pair.long_exchange not in self._gateways:  # pragma: no cover - missing-gateway guard
                    rejects["gateway_missing_long"] += 1
                    continue
                if pair.short_exchange not in self._gateways:  # pragma: no cover - missing-gateway guard
                    rejects["gateway_missing_short"] += 1
                    continue
                # A venue whose market list just collapsed cannot be trusted to
                # still list this symbol by fill time - entering there is how a
                # leg vanishes mid-position. Entry-only.
                if self._market_stability.is_unstable(pair.long_exchange):
                    rejects["market_list_unstable_long"] += 1
                    continue
                if self._market_stability.is_unstable(pair.short_exchange):
                    rejects["market_list_unstable_short"] += 1
                    continue
                if self._pending_delistings.blocks(sym, pair.long_exchange):
                    rejects["pending_delisting_long"] += 1
                    continue
                if self._pending_delistings.blocks(sym, pair.short_exchange):
                    rejects["pending_delisting_short"] += 1
                    continue
                if not self._tradability.is_tradable(sym, pair.long_exchange):
                    rejects["tradability_long"] += 1
                    continue
                if not self._tradability.is_tradable(
                    sym, pair.short_exchange
                ):  # pragma: no cover - tradability rejection (live race condition)
                    rejects["tradability_short"] += 1
                    continue
                long_f = self._symbol_filters.get(pair.long_exchange, sym)
                if long_f is not None and not long_f.tradable:  # pragma: no cover - SKYAIUSDT-class race; live-only
                    rejects["filters_not_tradable_long"] += 1
                    continue
                short_f = self._symbol_filters.get(pair.short_exchange, sym)
                if short_f is not None and not short_f.tradable:  # pragma: no cover - SKYAIUSDT-class race; live-only
                    rejects["filters_not_tradable_short"] += 1
                    continue

                # Survived both tradability checks
                pair_bucket = per_pair[_pair_key(pair)]
                pair_bucket["tradable"] += 1

                long_series = await _cached_get_series(sym, pair.long_exchange)
                short_series = await _cached_get_series(sym, pair.short_exchange)

                rate_stats = self._rate_service.compute(
                    long_series=long_series,
                    short_series=short_series,
                    now=now,
                )
                if rate_stats is None:  # pragma: no cover - empty/short rate-series guard
                    rejects["no_rate_stats"] += 1
                    continue

                pair_bucket["rate_stats_ok"] += 1

                prefilter_reason = self._rate_prefilter_reason(rate_stats, cfg)
                if prefilter_reason is not None:  # pragma: no cover - per-rule rejection branch
                    rejects[prefilter_reason] += 1
                    pair_bucket[prefilter_reason] += 1
                    continue

                pair_bucket["passed"] += 1
                candidates.append(
                    _RateCandidate(
                        symbol=sym,
                        pair=pair,
                        rate_stats=rate_stats,
                        long_series=long_series,
                        short_series=short_series,
                    )
                )

        logger.info(
            "scan_phase1_attribution",
            symbols=len(request.symbols),
            pairs=len(request.exchange_pairs),
            total_combos=len(request.symbols) * len(request.exchange_pairs),
            passed=len(candidates),
            # one field, not six per pair: nested here becomes
            # per_pair.<pair>.<counter> at the collector - 1152 fields on the
            # live venue list, over the cap, and the whole line is dropped .
            # Every pair keeps its row even when all six counters are zero:
            # measured-and-empty must stay distinguishable from never-scanned.
            per_pair=one_field(per_pair),
            per_pair_pairs=len(per_pair),
            **rejects,
        )

        return candidates, rejects

    @staticmethod
    def _rate_prefilter_reason(stats: RateStatistics, cfg: FilterConfig) -> str | None:
        """Return None if stats pass; otherwise return the failing check name."""
        if stats.avg_spread_apr_3d.as_percent < cfg.min_avg_spread_3d_apr.as_percent:
            return "low_avg_spread"
        if stats.stability_3d.fraction < cfg.min_rate_stability_3d.fraction:
            return "low_stability"
        if stats.data_hours < cfg.min_rate_history_hours:  # pragma: no cover - low-history rejection branch
            return "low_history"
        return None

    @staticmethod
    def _passes_rate_prefilter(stats: RateStatistics, cfg: FilterConfig) -> bool:
        """Backward-compat shim - kept for any external callers / tests."""
        return ScanOpportunitiesUseCase._rate_prefilter_reason(stats, cfg) is None

    def _book_bps(self, symbol: Symbol, exchange: Exchange, notional_usd: Decimal) -> Decimal | None:
        """One leg's crossing cost from its measured book, or None."""
        book = self._liquidity.leg_book(symbol=symbol, exchange=exchange)
        if book is None:
            return None
        return book_impact_bps(bid_ask_pct=book.bid_ask_pct, depth_usd=book.depth_usd, notional_usd=notional_usd)

    async def _build_pair_stats_from_candidate(
        self,
        candidate: _RateCandidate,
        request: ScanRequest,
        now: datetime,
    ) -> PairStats | None:
        """Fetch quotes and build full PairStats for a pre-filtered candidate."""
        long_gw = self._gateways[candidate.pair.long_exchange]
        short_gw = self._gateways[candidate.pair.short_exchange]

        try:
            long_quote, short_quote = await asyncio.gather(
                long_gw.get_quote(candidate.symbol),
                short_gw.get_quote(candidate.symbol),
            )
        except Exception as exc:  # pragma: no cover - per-candidate quote fetch failure
            logger.debug(
                "quote_fetch_failed",
                symbol=candidate.symbol,
                error=repr(exc),
            )
            return None

        liquidity_score = await self._liquidity.score(
            symbol=candidate.symbol,
            pair=candidate.pair,
            notional_usd=request.notional_usd,
        )

        # Price each leg's crossing from its measured book; a leg with no
        # measured book keeps the static half-spread (None below).
        long_book_bps: Decimal | None = None
        short_book_bps: Decimal | None = None
        if self._filter_config.scoring_cost_model == BOOK_IMPACT:
            long_book_bps = self._book_bps(candidate.symbol, candidate.pair.long_exchange, request.notional_usd)
            short_book_bps = self._book_bps(candidate.symbol, candidate.pair.short_exchange, request.notional_usd)

        return assemble_pair_stats(
            symbol=candidate.symbol,
            pair=candidate.pair,
            rate_stats=candidate.rate_stats,
            long_quote=long_quote,
            short_quote=short_quote,
            liquidity_score=liquidity_score,
            long_latest_rate=latest_rate(candidate.long_series),
            short_latest_rate=latest_rate(candidate.short_series),
            pessimistic_basis=self._filter_config.pessimistic_basis_enabled,
            long_half_spread_bps=self._half_spread_bps.get(candidate.pair.long_exchange, Decimal(0)),
            short_half_spread_bps=self._half_spread_bps.get(candidate.pair.short_exchange, Decimal(0)),
            bps_factor=self._filter_config.pessimistic_basis_bps_factor,
            long_book_bps=long_book_bps,
            short_book_bps=short_book_bps,
        )
