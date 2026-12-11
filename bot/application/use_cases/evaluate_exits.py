from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from structlog import get_logger

from bot.application.dto.balance import Balance
from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.funding_ledger import FundingLedger
from bot.application.ports.liquidity_checker import LiquidityChecker
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.watermark_store import InversionWatermarkStore
from bot.application.services.pair_stats_query import assemble_pair_stats, latest_rate
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.pair_stats import PairStats
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.services.config import FilterConfig
from bot.domain.services.exit_policy import ExitDecision, ExitPolicy, ExitTick
from bot.domain.services.liquidation_policy import (
    CrossMarginPolicy,
    LiquidationPolicy,
    MarginHealth,
    VenueMarginStatus,
)
from bot.domain.services.price_consensus import judge_price
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.money import Money, Price
from bot.domain.value_objects.symbol import Exchange, Symbol


logger = get_logger()

_LOOKBACK_DAYS = 7

# Output


@dataclass(frozen=True, slots=True)
class ExitEvaluation:
    position: Position
    decision: ExitDecision
    # Carried for the account-pressure overlay (defect-2): pick which position
    # to close when a venue's account margin is over the limit.
    unrealized_pnl: Money = field(default_factory=Money.zero)
    margin_status: MarginHealth | None = None
    # The mid each leg was quoted at when this decision was made. The close
    # path persists them on the close orders so exit execution cost is
    # measurable against the price the decision rested on -- the same thing the
    # scan mid does for entries.
    long_reference_price: Price | None = None
    short_reference_price: Price | None = None


@dataclass(frozen=True, slots=True)
class EvaluateExitsResult:
    evaluations: tuple[ExitEvaluation, ...]
    skipped: int  # positions skipped due to missing data (e.g. gateway quote failed)


@dataclass(frozen=True, slots=True)
class _Prepared:
    """One open position's own facts - everything that does not depend on the other positions. The
    cross margin model needs all of them before any decision, because a venue's ratio is a property
    of its whole book.
    """

    position: Position
    stats: PairStats | None
    unrealized_pnl: Money
    watermark: datetime | None
    settlements: Mapping[str, datetime] | None


# Use case


def _position_on_venue(position: Position, venue: str) -> bool:
    legs = (position.long_leg, position.short_leg)
    return any(leg is not None and leg.exchange == venue for leg in legs)


def _venues_of(prepared: list[_Prepared]) -> set[str]:
    venues: set[str] = set()
    for item in prepared:
        for leg in (item.position.long_leg, item.position.short_leg):
            if leg is not None:  # pragma: no cover - half-open guard
                venues.add(leg.exchange)
    return venues


def _select_account_pressure_exit(candidates: list[ExitEvaluation]) -> ExitEvaluation | None:
    """Pick which position to close to relieve a venue's margin pressure."""
    if not candidates:
        return None
    profitable = [e for e in candidates if e.unrealized_pnl.amount > 0]
    if profitable:
        return max(profitable, key=lambda e: e.unrealized_pnl.amount)
    with_margin = [(e.margin_status.min_ratio, e) for e in candidates if e.margin_status is not None]
    if with_margin:
        return min(with_margin, key=lambda pair: pair[0])[1]
    return candidates[0]  # no PnL edge and no margin info - relieve something


class EvaluateExitsUseCase:
    def __init__(
        self,
        *,
        positions: PositionRepository,
        rates: RateRepository,
        gateways: Mapping[Exchange, ExchangeGateway],
        fees: FeeProvider,
        liquidity: LiquidityChecker,
        watermarks: InversionWatermarkStore,
        clock: Clock,
        rate_service: RatePersistenceService,
        exit_policy: ExitPolicy,
        liquidation_policy: LiquidationPolicy,
        position_size_usd: Decimal,
        cross_margin_policy: CrossMarginPolicy | None = None,
        filter_config: FilterConfig | None = None,
        half_spread_bps_by_exchange: Mapping[Exchange, Decimal] | None = None,
        alternatives: tuple[ScoredOpportunity, ...] = (),
        funding_ledger: FundingLedger | None = None,
    ) -> None:
        self._positions = positions
        self._rates = rates
        self._gateways = gateways
        self._fees = fees
        self._liquidity = liquidity
        self._watermarks = watermarks
        self._clock = clock
        self._rate_service = rate_service
        self._exit_policy = exit_policy
        self._liquidation_policy = liquidation_policy
        # With a cross policy the pre-liq branch reads each venue's account
        # (equity, maintenance) instead of the leg's isolated margin; None
        # keeps the isolated model (backtester parity, revert).
        self._cross_margin_policy = cross_margin_policy
        self._position_size_usd = position_size_usd
        # When a venue first started disagreeing with the market, per position.
        # In memory on purpose, like the tick orchestrator's cooldowns: a
        # restart re-arms the grace, which is the safe direction - it can only
        # delay an exit by one window, never skip one, and the alternative is
        # schema for a 15-minute fact.
        self._veto_started_at: dict[PositionId, datetime] = {}
        self._filter_config = filter_config
        self._half_spread_bps = half_spread_bps_by_exchange or {}
        self._alternatives = alternatives
        # Read-only here: the exit policy's settlement-phase gate needs to know
        # when each leg last actually paid. None leaves the gate standing aside.
        self._funding_ledger = funding_ledger

    async def execute(self) -> EvaluateExitsResult:
        now = self._clock.now()
        open_positions = await self._positions.list_open()
        if not open_positions:
            return EvaluateExitsResult(evaluations=(), skipped=0)

        # Each position's own facts first, in parallel.
        prepared_items = await asyncio.gather(
            *(self._prepare_one(pos=p, now=now) for p in open_positions), return_exceptions=True
        )
        prepared: list[_Prepared] = []
        skipped = 0
        for item in prepared_items:
            if isinstance(item, BaseException):  # pragma: no cover - per-position evaluation error guard
                logger.warning("exit_evaluation_raised", error=repr(item))
                skipped += 1
                continue
            prepared.append(item)

        threshold = self._exit_policy.account_margin_exit_fraction
        balances: dict[str, Balance] = {}
        venue_status: dict[str, VenueMarginStatus] = {}
        if self._cross_margin_policy is not None or threshold > 0:
            balances = await self._fetch_balances(_venues_of(prepared))
        if self._cross_margin_policy is not None:
            venue_status = self._venue_margin_statuses(prepared, balances)

        results = await asyncio.gather(
            *(self._decide_one(item, venue_status=venue_status, now=now) for item in prepared),
            return_exceptions=True,
        )
        evaluations: list[ExitEvaluation] = []
        for result in results:
            if isinstance(result, BaseException):  # pragma: no cover - per-position evaluation error guard
                logger.warning("exit_evaluation_raised", error=repr(result))
                skipped += 1
                continue
            evaluations.append(result)

        # Account-pressure overlay (defect-2): if a venue's account margin is
        # over the limit, force a full exit of one position there.
        if threshold > 0:
            evaluations = await self._apply_account_pressure(evaluations, threshold, balances=balances)

        # Persist updated watermarks after all evaluations - we only touch the
        # ones that changed.
        for ev in evaluations:
            await self._watermarks.set(ev.position.id, ev.decision.new_inversion_watermark)

        return EvaluateExitsResult(evaluations=tuple(evaluations), skipped=skipped)

    async def _settlement_times(self, pos: Position) -> dict[str, datetime] | None:
        """When each leg's venue last paid this position."""
        if self._funding_ledger is None:
            return None
        times: dict[str, datetime] = {}
        for exchange in (pos.pair.long_exchange, pos.pair.short_exchange):
            try:
                at = await self._funding_ledger.last_recorded_at(position_id=pos.id, exchange=exchange)
            except Exception as exc:
                logger.warning(
                    "funding_settlement_time_unreadable",
                    position_id=pos.id.value,
                    exchange=exchange.name,
                    error=repr(exc)[:200],
                )
                return None
            if at is not None:
                times[exchange.name] = at
        return times

    async def _fetch_balances(self, venues: set[str]) -> dict[str, Balance]:
        """One balance per venue, in parallel; a venue that fails to answer is absent, and says so in
        the log. Absent is "cannot say" - never a zero, never a pass - so every reader treats it as
        blind.
        """

        async def one(venue: str) -> tuple[str, Balance | None]:
            gateway = self._gateways.get(Exchange(venue))
            if gateway is None:
                return venue, None
            try:
                return venue, await gateway.fetch_balance()
            except Exception as exc:
                # Conservative: can't confirm margin -> don't force-exit blind.
                logger.warning("venue_balance_unreadable", venue=venue, error=repr(exc)[:200])
                return venue, None

        results = await asyncio.gather(*(one(v) for v in sorted(venues)))
        return {venue: balance for venue, balance in results if balance is not None}

    def _venue_margin_statuses(
        self, prepared: list[_Prepared], balances: Mapping[str, Balance]
    ) -> dict[str, VenueMarginStatus]:
        """Cross-margin health of every venue holding one of our legs."""
        policy = self._cross_margin_policy
        if policy is None:  # pragma: no cover - caller only asks with a cross policy wired in
            return {}
        notionals: dict[str, list[Decimal]] = {}
        losing: dict[str, int] = {}
        for item in prepared:
            pos = item.position
            if pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - half-open guard
                continue
            qty = pos.long_leg.quantity.abs
            long_mark = item.stats.long_price.value if item.stats is not None else pos.long_leg.price.value
            short_mark = item.stats.short_price.value if item.stats is not None else pos.short_leg.price.value
            for venue, mark, pnl in (
                (pos.long_leg.exchange, long_mark, (long_mark - pos.long_leg.price.value) * qty),
                (pos.short_leg.exchange, short_mark, (pos.short_leg.price.value - short_mark) * qty),
            ):
                notionals.setdefault(venue, []).append(qty * mark)
                losing[venue] = losing.get(venue, 0) + (1 if pnl < 0 else 0)

        out: dict[str, VenueMarginStatus] = {}
        threshold = self._exit_policy.margin_pre_liq_fraction
        for venue, legs in notionals.items():
            balance = balances.get(venue)
            if balance is None:
                logger.warning("venue_margin_blind", venue=venue, legs=len(legs))
                continue
            status = policy.evaluate_venue(
                exchange=venue,
                equity=balance.total_equity.amount,
                leg_notionals=legs,
                venue_maintenance=(
                    balance.maintenance_margin.amount if balance.maintenance_margin is not None else None
                ),
            )
            out[venue] = status
            logger.info(
                "venue_margin",
                venue=venue,
                equity_usd=f"{status.equity:.2f}",
                notional_usd=f"{status.notional:.2f}",
                maintenance_usd=f"{status.maintenance:.2f}",
                maintenance_source=status.maintenance_source,
                margin_ratio=f"{status.margin_ratio:.3f}",
                legs=len(legs),
                losing_legs=losing.get(venue, 0),
            )
            if threshold > 0 and status.margin_ratio < threshold and not losing.get(venue):
                # The account reads thin but none of our legs is losing: that
                # is a reading (equity semantics, a sweep in flight), not a
                # liquidation in progress. Nothing fires; say so.
                logger.warning(
                    "venue_margin_low_without_losing_leg",
                    venue=venue,
                    margin_ratio=f"{status.margin_ratio:.3f}",
                    equity_usd=f"{status.equity:.2f}",
                    notional_usd=f"{status.notional:.2f}",
                )
        return out

    async def _apply_account_pressure(
        self,
        evaluations: list[ExitEvaluation],
        threshold: Decimal,
        balances: Mapping[str, Balance] | None = None,
    ) -> list[ExitEvaluation]:
        """Override one position per over-pressured venue to a full exit."""
        if balances is None:
            balances = await self._fetch_balances({exchange.name for exchange in self._gateways})
        pressured = {venue for venue, balance in balances.items() if balance.margin_ratio > threshold}
        if not pressured:
            return evaluations

        result = list(evaluations)
        for venue in sorted(pressured):
            candidates = [
                ev for ev in result if not ev.decision.should_exit and _position_on_venue(ev.position, venue)
            ]
            chosen = _select_account_pressure_exit(candidates)
            if chosen is None:
                continue
            result[result.index(chosen)] = replace(
                chosen,
                decision=replace(
                    chosen.decision,
                    should_exit=True,
                    reason=ExitReason.BASIS_DIVERGED,
                    branch="account_pressure",
                    new_inversion_watermark=None,
                ),
            )
            logger.info(
                "account_pressure_exit",
                venue=venue,
                position_id=chosen.position.id.value,
                symbol=str(chosen.position.symbol),
                unrealized_pnl_usd=f"{chosen.unrealized_pnl.amount:+.4f}",
            )
        return result

    async def _prepare_one(self, *, pos: Position, now: datetime) -> _Prepared:
        stats = await self._build_current_stats(pos=pos, now=now)
        # If stats can't be built, still let ExitPolicy decide based on
        # funding/age/PnL - pass stats=None.
        watermark = await self._watermarks.get(pos.id)
        # Unrealized PnL: basis PnL + funding, using current quotes.
        unrealized_pnl = self._compute_unrealized_pnl(pos=pos, stats=stats) if stats is not None else Money.zero()
        return _Prepared(
            position=pos,
            stats=stats,
            unrealized_pnl=unrealized_pnl,
            watermark=watermark,
            settlements=await self._settlement_times(pos),
        )

    def _margin_status(
        self, *, pos: Position, stats: PairStats, venue_status: Mapping[str, VenueMarginStatus]
    ) -> MarginHealth | None:
        """The margin model's reading of this position, or None when it cannot read (a leg's venue had
        no balance this tick).
        """
        if pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - half-open guard
            return None
        if self._cross_margin_policy is None:
            # Isolated per-leg model. Per-leg ACTUAL leverage captured at open
            # (defect-1).
            return self._liquidation_policy.evaluate(
                long_entry=pos.long_leg.price.value,
                short_entry=pos.short_leg.price.value,
                long_price_now=stats.long_price.value,
                short_price_now=stats.short_price.value,
                qty_abs=pos.long_leg.quantity.abs,
                long_leverage=pos.long_leg.leverage,
                short_leverage=pos.short_leg.leverage,
            )
        status = self._cross_margin_policy.evaluate(
            long_exchange=pos.long_leg.exchange,
            short_exchange=pos.short_leg.exchange,
            long_entry=pos.long_leg.price.value,
            short_entry=pos.short_leg.price.value,
            long_price_now=stats.long_price.value,
            short_price_now=stats.short_price.value,
            qty_abs=pos.long_leg.quantity.abs,
            venues=venue_status,
        )
        if status is None:
            logger.warning(
                "margin_status_blind",
                position_id=pos.id.value,
                symbol=str(pos.symbol),
                long_venue=pos.long_leg.exchange,
                short_venue=pos.short_leg.exchange,
            )
        return status

    async def _decide_one(
        self, item: _Prepared, *, venue_status: Mapping[str, VenueMarginStatus], now: datetime
    ) -> ExitEvaluation:
        pos, stats, unrealized_pnl = item.position, item.stats, item.unrealized_pnl
        margin_status = self._margin_status(pos=pos, stats=stats, venue_status=venue_status) if stats else None

        tick = ExitTick(
            position=pos,
            unrealized_pnl=unrealized_pnl,
            current_stats=stats,
            alternatives=self._alternatives,
            now=now,
            position_size_usd=self._position_size_usd,
            inversion_started_at=item.watermark,
            margin_status=margin_status,
            last_funding_settlement=item.settlements,
        )
        decision = self._exit_policy.evaluate(tick)
        decision = await self._veto_on_dislocated_price(decision=decision, pos=pos, stats=stats)

        # Diagnostic log only for actual exits. Hold decisions stay quiet
        # because /positions output and the per-tick attribution log already
        # cover the "still holding" case.
        if decision.should_exit:
            current_apr = (
                stats.current_spread.apr.fraction if stats is not None and stats.current_spread is not None else None
            )
            avg_apr_3d = stats.avg_spread_apr_3d.fraction if stats is not None else None
            logger.info(
                "exit_decision_made",
                position_id=pos.id.value,
                symbol=str(pos.symbol),
                pair=f"{pos.pair.long_exchange}/{pos.pair.short_exchange}",
                branch=decision.branch,
                reason=decision.reason.value if decision.reason else None,
                hold_hours=f"{pos.hold_duration_hours(now=now):.2f}",
                unrealized_pnl_usd=f"{unrealized_pnl.amount:+.4f}",
                funding_received_usd=f"{pos.funding_received.amount:+.4f}",
                fees_paid_usd=f"{pos.fees_paid.amount:.4f}",
                current_apr=f"{current_apr:+.6f}" if current_apr is not None else None,
                avg_spread_apr_3d=f"{avg_apr_3d:+.6f}" if avg_apr_3d is not None else None,
                inversion_watermark=(
                    decision.new_inversion_watermark.isoformat() if decision.new_inversion_watermark else None
                ),
            )

        return ExitEvaluation(
            position=pos,
            decision=decision,
            unrealized_pnl=unrealized_pnl,
            margin_status=margin_status,
            long_reference_price=stats.long_price if stats is not None else None,
            short_reference_price=stats.short_price if stats is not None else None,
        )

    # Branches whose entire evidence is a PRICE.
    _PRICE_DRIVEN_BRANCHES = frozenset({"margin_pre_liq", "venue_margin_pre_liq", "hard_stop_loss"})

    # How long a venue may disagree before we believe it.
    _MAX_VETO_MINUTES = 15

    async def _veto_on_dislocated_price(
        self, *, decision: ExitDecision, pos: Position, stats: PairStats | None
    ) -> ExitDecision:
        """Hold off a price-driven exit when the price is one venue's alone."""
        if not decision.should_exit or decision.branch not in self._PRICE_DRIVEN_BRANCHES or stats is None:
            self._veto_started_at.pop(pos.id, None)
            return decision

        pair = pos.pair
        references = await self._reference_prices(symbol=pos.symbol, exclude=(pair.long_exchange, pair.short_exchange))
        for leg_exchange, leg_price in (
            (pair.long_exchange, stats.long_price.value),
            (pair.short_exchange, stats.short_price.value),
        ):
            verdict = judge_price(leg_price, references)
            if not verdict.is_outlier():
                continue
            started = self._veto_started_at.setdefault(pos.id, self._clock.now())
            disagreeing_for = (self._clock.now() - started).total_seconds() / 60
            if disagreeing_for > self._MAX_VETO_MINUTES:
                logger.warning(
                    "exit_veto_expired_dislocation_persisted",
                    position_id=pos.id.value,
                    symbol=str(pos.symbol),
                    venue=leg_exchange.name,
                    minutes=f"{disagreeing_for:.1f}",
                    deviation=f"{verdict.deviation:.4f}",
                )
                return decision
            logger.warning(
                "exit_vetoed_price_dislocated",
                position_id=pos.id.value,
                symbol=str(pos.symbol),
                branch=decision.branch,
                venue=leg_exchange.name,
                venue_price=str(leg_price),
                consensus_median=str(verdict.median),
                deviation=f"{verdict.deviation:.4f}",
                references=verdict.reference_count,
                disagreeing_for_min=f"{disagreeing_for:.1f}",
            )
            return ExitDecision(
                should_exit=False,
                reason=None,
                new_inversion_watermark=decision.new_inversion_watermark,
                branch=f"vetoed:{decision.branch}",
            )
        self._veto_started_at.pop(pos.id, None)
        return decision

    async def _reference_prices(self, *, symbol: Symbol, exclude: tuple[Exchange, ...]) -> list[Decimal]:
        """Mid prices for the same symbol on every OTHER configured venue."""
        others = [(name, gw) for name, gw in self._gateways.items() if name not in exclude]
        if not others:
            return []
        quotes = await asyncio.gather(*(gw.get_quote(symbol) for _name, gw in others), return_exceptions=True)
        prices: list[Decimal] = []
        for quote in quotes:
            if isinstance(quote, BaseException):
                continue
            mid = (quote.bid.value + quote.ask.value) / 2
            if mid > 0:
                prices.append(mid)
        return prices

    async def _build_current_stats(self, *, pos: Position, now: datetime) -> PairStats | None:
        pair = pos.pair
        long_gw = self._gateways.get(pair.long_exchange)
        short_gw = self._gateways.get(pair.short_exchange)
        if long_gw is None or short_gw is None:  # pragma: no cover - missing-gateway guard; covered by integration
            return None

        try:
            long_series, short_series, long_quote, short_quote = await asyncio.gather(
                self._rates.get_series(
                    symbol=pos.symbol,
                    exchange=pair.long_exchange,
                    until=now,
                    lookback_days=_LOOKBACK_DAYS,
                ),
                self._rates.get_series(
                    symbol=pos.symbol,
                    exchange=pair.short_exchange,
                    until=now,
                    lookback_days=_LOOKBACK_DAYS,
                ),
                long_gw.get_quote(pos.symbol),
                short_gw.get_quote(pos.symbol),
            )
        except Exception as exc:
            logger.debug("stats_build_failed", symbol=str(pos.symbol), error=repr(exc))
            return None

        rate_stats = self._rate_service.compute(
            long_series=long_series,
            short_series=short_series,
            now=now,
        )
        if rate_stats is None:  # pragma: no cover - empty-rate-series guard
            return None

        liquidity_score = await self._liquidity.score(
            symbol=pos.symbol,
            pair=pair,
            notional_usd=self._position_size_usd,
        )

        return assemble_pair_stats(
            symbol=pos.symbol,
            pair=pair,
            rate_stats=rate_stats,
            long_quote=long_quote,
            short_quote=short_quote,
            liquidity_score=liquidity_score,
            long_latest_rate=latest_rate(long_series),
            short_latest_rate=latest_rate(short_series),
            pessimistic_basis=self._filter_config.pessimistic_basis_enabled if self._filter_config else False,
            long_half_spread_bps=self._half_spread_bps.get(pair.long_exchange, Decimal(0)),
            short_half_spread_bps=self._half_spread_bps.get(pair.short_exchange, Decimal(0)),
            bps_factor=self._filter_config.pessimistic_basis_bps_factor if self._filter_config else Decimal(1),
        )

    def _compute_unrealized_pnl(self, *, pos: Position, stats: PairStats) -> Money:
        """Mark-to-market basis PnL + accumulated funding - fees."""
        if pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - half-open position guard
            return pos.funding_received

        return pos.unrealized_net_pnl(
            long_current_price=stats.long_price,
            short_current_price=stats.short_price,
        )
