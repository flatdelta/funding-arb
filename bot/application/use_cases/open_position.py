"""Opens a hedged position across two exchanges. The two place_order calls cannot be atomic (different
counterparties), so the use case uses a saga-style rollback.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from structlog import get_logger

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderTimeInForce,
    OrderType,
)
from bot.application.ports.clock import Clock
from bot.application.ports.event_bus import EventBus
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.executor import ExecutorPort, LegExecutionResult
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.funding_submitter import FundingRequest, FundingSubmitter
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.ports.notifier import Notifier, Severity
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.services.maker_execution_policy import LegSpec, MakerConfig
from bot.application.use_cases.kill_switch import KillSwitchUseCase
from bot.application.use_cases.margin_monitor import MarginCheck
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.order import Order
from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import FeeSource, LegRole, OrderState
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import PositionId
from bot.domain.services.entry_validator import (
    EntryValidator,
    RejectionReason,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import combine_restrictive


logger = get_logger()


def _unwind_cost(opened: OrderResult, unwound: OrderResult) -> str:
    """What the round-trip cost, for the operator-facing message."""
    if opened.fill_price is None or unwound.fill_price is None:  # pragma: no cover - filled implies a price
        return "unknown"
    slippage = (opened.fill_price.value - unwound.fill_price.value) * unwound.filled_quantity.value
    return f"${slippage:.2f} of spread, plus taker fees both ways"


# Reason-code prefixes for the entry-rejection journal. A cap
# refusal is journaled as LEG_OPEN_REJECTED like any venue refusal - the
# orchestrator cools the (symbol, venue) down the same way - and the
# detail string starts with one of these so the journal can count the
# cap apart from the venue:
#     where rejection = 'leg_open_rejected' and detail LIKE 'entry_price_cap%'
ENTRY_PRICE_CAP_UNFILLED = "entry_price_cap_unfilled"  # no liquidity inside the cap
ENTRY_PRICE_CAP_PARTIAL = "entry_price_cap_partial"  # partial first leg too small to hedge
ENTRY_PRICE_CAP_NO_QUOTE = "entry_price_cap_no_quote"  # venue could not be quoted to price the cap


@dataclass(frozen=True, slots=True)
class _LegPricing:
    """How one entry leg is priced: a naked MARKET (legacy) or a LIMIT IOC capped at `mid * (1 +/-
    cap_bps)` off a fresh quote.
    """

    limit_price: Price | None = None
    mid: Price | None = None
    cap_bps: Decimal | None = None

    @property
    def order_type(self) -> str:
        return "market" if self.limit_price is None else "limit"

    def request(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        side: Side,
        quantity: Quantity,
        client_order_id: str,
    ) -> OrderRequest:
        if self.limit_price is None:
            return OrderRequest(
                symbol=symbol,
                exchange=exchange,
                side=side,
                quantity=quantity,
                order_type=OrderType.MARKET,
                client_order_id=client_order_id,
            )
        return OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=side,
            quantity=quantity,
            order_type=OrderType.LIMIT,
            limit_price=self.limit_price,
            client_order_id=client_order_id,
            time_in_force=OrderTimeInForce.IOC,
        )


def _filled_qty(result: OrderResult) -> Decimal:
    """What a leg actually got."""
    if result.fill_price is None or result.filled_quantity.value <= 0:
        return Decimal(0)
    return result.filled_quantity.value


def _leg_refusal_reason(leg: str, exchange: Exchange, result: OrderResult, pricing: _LegPricing) -> str:
    """Journal detail for a leg that got nothing."""
    if result.status is OrderStatus.CANCELLED and pricing.limit_price is not None:
        return (
            f"{ENTRY_PRICE_CAP_UNFILLED}: {leg} leg on {exchange} found no liquidity within "
            f"{pricing.cap_bps} bps of mid {pricing.mid.value if pricing.mid is not None else '?'} "
            f"(cap {pricing.limit_price.value})"
        )
    detail = f": {result.reject_detail}" if result.reject_detail else ""
    return f"{leg} leg {result.status.value} on {exchange}{detail}"[:500]


# Result types


class OpenOutcome(StrEnum):
    OPENED = "opened"
    REJECTED = "rejected"
    HALF_OPEN = "half_open"
    UNKNOWN = "unknown"  # transport error mid-open


@dataclass(frozen=True, slots=True)
class Opened:
    """Both legs filled and persisted."""

    position: Position
    outcome: OpenOutcome = OpenOutcome.OPENED


@dataclass(frozen=True, slots=True)
class Rejected:
    """Validation failed, or one leg failed and rollback succeeded."""

    reason: str  # free-form for logs
    rejection: RejectionReason | None
    outcome: OpenOutcome = OpenOutcome.REJECTED
    # Venue(s) whose leg deterministically refused (set only for
    # LEG_OPEN_REJECTED).
    failed_exchanges: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HalfOpen:
    """One leg filled, the other failed, and rollback also failed."""

    position: Position  # persisted in FAILED state
    long_result: OrderResult | None
    short_result: OrderResult | None
    rollback_result: OrderResult | None
    outcome: OpenOutcome = OpenOutcome.HALF_OPEN


@dataclass(frozen=True, slots=True)
class OpenUnknown:
    """Transport error during open; exchange leg state is not known."""

    position: Position  # persisted in UNKNOWN state
    reason: str
    outcome: OpenOutcome = OpenOutcome.UNKNOWN


OpenDecision = Opened | Rejected | HalfOpen | OpenUnknown


# Request


@dataclass(frozen=True, slots=True)
class OpenRequest:
    """Parameters for opening a hedge."""

    opportunity: ScoredOpportunity
    quantity: Quantity  # absolute; signs determined by pair
    live_entry_basis: SlippagePct
    live_spread_hourly: Decimal
    min_live_spread_hourly: Decimal


# Use case


class OpenPositionUseCase:
    def __init__(
        self,
        *,
        uow_factory: Callable[..., Any],  # () -> UnitOfWork
        gateways: Mapping[Exchange, ExchangeGateway],
        event_bus: EventBus,
        notifier: Notifier,
        clock: Clock,
        validator: EntryValidator,
        fee_provider: FeeProvider,
        positions: PositionRepository,
        max_positions: int,
        symbol_filters: SymbolFiltersProvider,
        kill_switch: KillSwitchUseCase | None = None,
        target_leverage: int = 1,
        margin_mode: str = "cross",
        max_basis_deterioration: Decimal = Decimal("0"),
        executor: ExecutorPort | None = None,
        maker_config: MakerConfig | None = None,
        maker_halt_switch: HaltSwitch | None = None,
        funding_submitter: FundingSubmitter | None = None,
        funding_amount_usd: Decimal = Decimal(0),
        funding_currency: str = "USDT",
        funding_currency_by_venue: Mapping[str, str] | None = None,
        funding_target_usd: Decimal | None = None,
        entry_price_caps: Mapping[Exchange, Decimal] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._gateways = gateways
        self._event_bus = event_bus
        self._notifier = notifier
        self._clock = clock
        self._validator = validator
        self._fee_provider = fee_provider
        self._positions = positions
        # Production DI always wires InMemorySymbolFiltersProvider; tests pass
        # NullSymbolFiltersProvider() explicitly when they don't care about
        # filters. The use case stays in pure application layer - no
        # infrastructure import here.
        self._symbol_filters = symbol_filters
        self._max_positions = max_positions
        self._kill_switch = kill_switch
        # Leverage configuration. target_leverage=1 (the constructor default)
        # is intentional: tests that don't care about leverage get a
        # no-op-equivalent behaviour (the gateway is asked to set 1x, which on
        # every supported exchange is a valid request). Production wiring
        # passes int(settings.leverage) - see presentation/bot.py /
        # __main__.py.
        if target_leverage < 1:
            raise ValueError(f"target_leverage must be >= 1, got {target_leverage}")
        self._target_leverage = target_leverage
        self._margin_mode = margin_mode
        # Pre-fill basis freshness tolerance. 0 disables. See
        # _prefill_basis_check docstring + the call site in execute() for
        # rationale.
        if max_basis_deterioration < 0:
            raise ValueError(f"max_basis_deterioration must be >= 0, got {max_basis_deterioration}")
        self._max_basis_deterioration = max_basis_deterioration
        self._executor = executor
        self._maker_config = maker_config
        # Treasury intake (PR: bot caller integration). When ``funding_submitter``
        # is wired and ``funding_amount_usd`` > 0, a margin-rejected open also
        # submits an idempotent FundingRequest to top up the unsafe venues.
        if funding_amount_usd < 0:
            raise ValueError(f"funding_amount_usd must be >= 0, got {funding_amount_usd}")
        self._funding = funding_submitter
        self._funding_amount = funding_amount_usd
        self._funding_currency = funding_currency
        # Per-venue settlement currency.
        self._funding_currency_by_venue = dict(funding_currency_by_venue or {})
        # Fund a starved venue UP TO this free-margin level (deficit-aware),
        # flooring at funding_amount_usd. None -> flat funding_amount_usd.
        self._funding_target = funding_target_usd
        self._maker_halt_switch = maker_halt_switch
        # Per-venue price cap (bps) for IOC entry legs. None keeps the
        # naked-MARKET path.
        self._entry_price_caps = dict(entry_price_caps) if entry_price_caps is not None else None

    async def execute(self, request: OpenRequest) -> OpenDecision:
        opp = request.opportunity
        pair = opp.pair

        # 1. Pre-trade validation
        decision = self._validator.validate(
            opportunity=opp,
            live_entry_basis=request.live_entry_basis,
            live_spread_hourly=request.live_spread_hourly,
            min_live_spread_hourly=request.min_live_spread_hourly,
        )
        if not decision.accepted:
            return Rejected(
                reason=f"entry validation failed: {decision.reason}",
                rejection=decision.reason,
            )

        # 1b. Slot + duplicate guard (inside UC, not presentation)
        open_positions = await self._positions.list_open()
        if len(open_positions) >= self._max_positions:
            return Rejected(
                reason=f"max_positions reached ({self._max_positions})",
                rejection=RejectionReason.MAX_POSITIONS_REACHED,
            )
        if await self._positions.exists_open_for_symbol(opp.symbol):
            return Rejected(
                reason=f"already have an OPEN position on {opp.symbol}",
                rejection=RejectionReason.DUPLICATE_SYMBOL,
            )

        # 2. Resolve gateways
        long_gw = self._gateways.get(pair.long_exchange)
        short_gw = self._gateways.get(pair.short_exchange)
        if long_gw is None or short_gw is None:
            return Rejected(
                reason=f"missing gateway for {pair.long_exchange} or {pair.short_exchange}",
                rejection=None,
            )

        # 2b. Kill-switch guard
        # Halt / daily-loss / margin all evaluated here. Short-circuits at the
        # first blocker to save network calls (see KillSwitchUseCase).
        if self._kill_switch is not None:
            verdict = await self._kill_switch.check(exchanges=[pair.long_exchange, pair.short_exchange])
            if not verdict.allowed:
                reasons = "; ".join(verdict.reasons)
                logger.warning(
                    "kill_switch_blocked_open",
                    symbol=str(opp.symbol),
                    long_exchange=str(pair.long_exchange),
                    short_exchange=str(pair.short_exchange),
                    reasons=reasons,
                )
                # Pick the most specific RejectionReason we can - margin
                # signals use MARGIN_INSUFFICIENT, everything else falls back
                # to EXCHANGE_UNAVAILABLE (halt / daily-loss don't have their
                # own enum members and operationally they're "service
                # unavailable" to the scanner).
                margin_block = verdict.margin is not None and not verdict.margin.all_safe
                reason_enum = (
                    RejectionReason.MARGIN_INSUFFICIENT if margin_block else RejectionReason.EXCHANGE_UNAVAILABLE
                )
                if margin_block:
                    await self._maybe_request_funding(verdict.margin, opp.symbol)
                return Rejected(
                    reason=f"kill-switch blocked entry: {reasons}",
                    rejection=reason_enum,
                )

        # 2c. Apply precision filters
        # Exchanges reject quantities that don't match their stepSize filter.
        rounded_quantity, filter_rejection = self._apply_symbol_filters(
            opp=opp,
            raw_quantity=request.quantity,
        )
        if filter_rejection is not None:
            logger.warning(
                "entry_rejected_by_filters",
                symbol=str(opp.symbol),
                reason=filter_rejection.reason,
            )
            return filter_rejection

        # 2.5. Pre-flight: set leverage on both gateways
        # Per-open call (not a startup probe) so that operator-driven changes
        # to the configured leverage take effect on the next opened position
        # without a bot restart, and so that exchange- side per-symbol caps are
        # surfaced at the moment they apply.
        #
        # Both legs must succeed before we place any order.
        leverage_setup = await self._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=opp.symbol,
        )
        if isinstance(leverage_setup, Rejected):  # pragma: no cover - leverage-rejection path covered in live runs
            return leverage_setup
        long_leverage, short_leverage = leverage_setup

        # 2.6. Pre-fill freshness check
        # Between scan_tick (which measured opp.stats.entry_basis from the
        # orderbook mid) and now, 5-15 seconds have passed: leverage setup
        # round-trips to both exchanges, plus the time spent in scoring,
        # ranking, filtering.
        #
        # We requote both legs and compare to the scan-time basis.
        if self._max_basis_deterioration > 0:
            prefill_rejection = await self._prefill_basis_check(
                opp=opp,
                long_gw=long_gw,
                short_gw=short_gw,
            )
            if prefill_rejection is not None:
                return prefill_rejection

        # Pre-allocate PositionId so Order records can reference it from the
        # moment they're created in PENDING state, before Position itself is
        # persisted (Position goes to DB only at finalize, or via
        # mark_failed/mark_unknown on failure paths).
        pid = PositionId.generate()

        # When enabled, both legs are placed concurrently via the maker policy.
        # Legacy sequential path (below) stays in place for the disabled case;
        # flipping the flag is the only operator action needed to switch.
        if (
            self._executor is not None
            and self._maker_config is not None
            and self._maker_config.enabled
            and not await self._maker_executor_halted()
        ):
            return await self._open_via_executor(
                opp=opp,
                pair=pair,
                pid=pid,
                rounded_quantity=rounded_quantity,
                long_gw=long_gw,
                short_gw=short_gw,
                long_leverage=long_leverage,
                short_leverage=short_leverage,
            )

        # 3. Place long leg (PENDING -> submit -> terminal)
        # Price the leg first - a LIMIT IOC capped off a fresh quote, or a
        # naked MARKET when the cap is off. A venue that cannot be quoted is
        # not crossed blind.
        long_pricing = await self._price_leg(
            gw=long_gw, exchange=pair.long_exchange, symbol=opp.symbol, side=Side.LONG
        )
        if isinstance(long_pricing, Rejected):
            return long_pricing
        long_order = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=pair.long_exchange,
            symbol=opp.symbol,
            side=Side.LONG,
            order_type=long_pricing.order_type,
            quantity=rounded_quantity,
            limit_price=long_pricing.limit_price,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.long_price,
        )
        await self._persist_order(long_order)
        logger.info(
            "order_pending",
            order_id=long_order.id.value,
            client_order_id=long_order.client_order_id,
            position_id=pid.value,
            leg_role=long_order.leg_role.value,
            exchange=str(long_order.exchange),
            symbol=str(long_order.symbol),
            quantity=str(rounded_quantity.value),
        )

        long_req = long_pricing.request(
            symbol=opp.symbol,
            exchange=pair.long_exchange,
            side=Side.LONG,
            quantity=rounded_quantity,
            client_order_id=long_order.client_order_id,
        )
        try:
            long_res = await long_gw.place_order(long_req)
        except Exception as exc:  # transport error
            logger.error(
                "order_transport_error",
                order_id=long_order.id.value,
                leg_role=long_order.leg_role.value,
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            long_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(long_order)
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"long leg transport error ({type(exc).__name__})",
            )

        await self._record_order_result(long_order, long_res)
        long_filled = _filled_qty(long_res)
        if long_filled <= 0:
            logger.warning(
                "long_leg_fill_failed",
                order_id=long_order.id.value,
                status=long_res.status.value,
            )
            return Rejected(
                reason=_leg_refusal_reason("long", pair.long_exchange, long_res, long_pricing),
                rejection=RejectionReason.LEG_OPEN_REJECTED,
                failed_exchanges=(pair.long_exchange.name,),
            )
        if long_filled < rounded_quantity.value:
            # A capped IOC took what the book offered inside the cap and let
            # the rest go. The hedge is sized to this, not to the plan.
            logger.warning(
                "entry_leg_partial_fill",
                leg="long",
                exchange=str(pair.long_exchange),
                symbol=str(opp.symbol),
                requested=str(rounded_quantity.value),
                filled=str(long_filled),
            )

        # 4. Place short leg
        # Sized to what the long actually got, on the short venue's lot grid. A
        # partial too small for the short venue's minimum cannot be hedged:
        # unwind it rather than carry a naked sliver.
        hedge_qty, too_small = self._hedge_quantity(opp=opp, long_filled=long_filled)
        if too_small:
            return await self._rollback_long(
                opp=opp,
                pid=pid,
                quantity=Quantity(long_filled),
                long_gw=long_gw,
                long_order=long_order,
                long_res=long_res,
                short_res=None,
                why=(
                    f"{ENTRY_PRICE_CAP_PARTIAL}: long leg filled {long_filled} of {rounded_quantity.value} "
                    f"on {pair.long_exchange}; {hedge_qty} is below {pair.short_exchange}'s minimum, hedge impossible"
                ),
                failed_exchange=pair.long_exchange,
            )

        short_pricing = await self._price_leg(
            gw=short_gw, exchange=pair.short_exchange, symbol=opp.symbol, side=Side.SHORT
        )
        if isinstance(short_pricing, Rejected):
            return await self._rollback_long(
                opp=opp,
                pid=pid,
                quantity=Quantity(long_filled),
                long_gw=long_gw,
                long_order=long_order,
                long_res=long_res,
                short_res=None,
                why=short_pricing.reason,
                failed_exchange=pair.short_exchange,
            )
        short_order = Order.new_pending(
            leg_role=LegRole.OPEN_SHORT,
            exchange=pair.short_exchange,
            symbol=opp.symbol,
            side=Side.SHORT,
            order_type=short_pricing.order_type,
            quantity=Quantity(hedge_qty),
            limit_price=short_pricing.limit_price,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.short_price,
        )
        await self._persist_order(short_order)
        logger.info(
            "order_pending",
            order_id=short_order.id.value,
            client_order_id=short_order.client_order_id,
            position_id=pid.value,
            leg_role=short_order.leg_role.value,
            exchange=str(short_order.exchange),
            symbol=str(short_order.symbol),
            quantity=str(hedge_qty),
        )

        short_req = short_pricing.request(
            symbol=opp.symbol,
            exchange=pair.short_exchange,
            side=Side.SHORT,
            quantity=Quantity(hedge_qty),
            client_order_id=short_order.client_order_id,
        )
        try:
            short_res = await short_gw.place_order(short_req)
        except Exception as exc:  # transport error on SHORT - dangerous
            logger.error(
                "order_transport_error",
                order_id=short_order.id.value,
                leg_role=short_order.leg_role.value,
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            short_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(short_order)
            # CRITICAL: LONG is FILLED, SHORT state unknown. Do not rollback -
            # rolling back would double-close if SHORT actually succeeded.
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=(f"short leg transport error after long FILLED ({type(exc).__name__})"),
            )

        await self._record_order_result(short_order, short_res)
        short_filled = _filled_qty(short_res)
        if short_filled <= 0:
            # Short failed deterministically - try to unwind long.
            logger.warning(
                "short_leg_fill_failed",
                order_id=short_order.id.value,
                status=short_res.status.value,
            )
            return await self._rollback_long(
                opp=opp,
                pid=pid,
                quantity=Quantity(long_filled),
                long_gw=long_gw,
                long_order=long_order,
                long_res=long_res,
                short_res=short_res,
                why=_leg_refusal_reason("short", pair.short_exchange, short_res, short_pricing),
                failed_exchange=pair.short_exchange,
            )

        # 4b. Hedge mismatch: trim the long's excess
        # short_filled <= hedge_qty <= long_filled, so only the long can carry
        # excess: a short IOC that filled part of its size, or a lot-grid gap
        # between the venues. Flatten the excess with a reduce-only MARKET and
        # record the position at the hedged size.
        hedged = min(long_filled, short_filled)
        if long_filled > hedged:
            logger.warning(
                "entry_leg_partial_fill",
                leg="short",
                exchange=str(pair.short_exchange),
                symbol=str(opp.symbol),
                requested=str(hedge_qty),
                filled=str(short_filled),
            )
            mishap = await self._trim_long_excess(
                opp=opp,
                pid=pid,
                long_gw=long_gw,
                long_filled=long_filled,
                hedged=hedged,
                long_res=long_res,
                short_res=short_res,
            )
            if mishap is not None:
                return mishap

        # 5. Both filled - reconcile fees, then finalize aggregate
        # v8: per-order fee reconciliation. SYNC (per design choice) but after
        # both legs are hedged - the critical price-sensitive window is the gap
        # between long fill and short fill, which we do not extend.
        await self._reconcile_order_fees(order=long_order, gateway=long_gw)
        await self._reconcile_order_fees(order=short_order, gateway=short_gw)

        return await self._finalize(
            opp=opp,
            pid=pid,
            quantity=Quantity(hedged),
            long_res=long_res,
            short_res=short_res,
            long_order=long_order,
            short_order=short_order,
            long_leverage=long_leverage,
            short_leverage=short_leverage,
            request_entry_slippage=request.live_entry_basis,
        )

    # internal helpers

    async def _rollback_long(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
        quantity: Quantity,
        long_gw: ExchangeGateway,
        long_order: Order,
        long_res: OrderResult,
        short_res: OrderResult | None,
        why: str,
        failed_exchange: Exchange,
    ) -> OpenDecision:
        """Try to close the LONG leg. Returns Rejected on success, HalfOpen on deterministic unwind
        failure, OpenUnknown on transport error.
        """
        rollback_order = Order.new_pending(
            leg_role=LegRole.ROLLBACK_LONG,
            exchange=opp.pair.long_exchange,
            symbol=opp.symbol,
            side=Side.SHORT,  # opposite side to flatten
            order_type="market",
            quantity=quantity,
            limit_price=None,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.long_price,
        )
        await self._persist_order(rollback_order)
        logger.info(
            "rollback_pending",
            order_id=rollback_order.id.value,
            position_id=pid.value,
            symbol=str(opp.symbol),
            exchange=str(opp.pair.long_exchange),
            quantity=str(quantity.value),
            why=why,
        )

        unwind_req = OrderRequest(
            symbol=opp.symbol,
            exchange=opp.pair.long_exchange,
            side=Side.SHORT,
            quantity=quantity,
            order_type=OrderType.MARKET,
            client_order_id=rollback_order.client_order_id,
            # reduce_only=True bypasses cooldown checks (e.g. Aster -5018
            # max-notional cooldown registered by gateway after a runtime
            # rejection) -- rollback always reduces existing exposure, never
            # opens new. Without this, a symbol-level cooldown could orphan a
            # freshly-filled long leg.
            reduce_only=True,
        )
        try:
            rollback_res = await long_gw.place_order(unwind_req)
        except Exception as exc:
            logger.error(
                "rollback_transport_error",
                order_id=rollback_order.id.value,
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            rollback_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(rollback_order)
            # We tried to unwind but don't know if it happened.
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"rollback transport error ({type(exc).__name__})",
            )

        await self._record_order_result(rollback_order, rollback_res)

        if rollback_res.is_filled:
            # A rolled-back entry never becomes an OPEN position, so the A2
            # FeeReconcileLoop (which walks open positions only) will never
            # revisit these two orders - reconcile the round-trip's fees now or
            # the inline values are frozen forever.
            await self._reconcile_order_fees(order=long_order, gateway=long_gw)
            await self._reconcile_order_fees(order=rollback_order, gateway=long_gw)
            # Clean unwind - treat as a normal rejection, no half-open state.
            await self._notifier.send(
                severity=Severity.WARNING,
                message=(
                    f"No entry on {opp.symbol}: {why}. "
                    f"The {opp.pair.long_exchange} LONG was already filled and has been unwound - "
                    f"cost {_unwind_cost(long_res, rollback_res)}. "
                    f"This pair is now on cooldown."
                ),
            )
            return Rejected(
                reason=f"{why}; long rolled back",
                rejection=RejectionReason.LEG_OPEN_REJECTED,
                failed_exchanges=(failed_exchange.name,),
            )

        # Rollback explicitly failed - deterministic HALF-OPEN.
        await self._reconcile_order_fees(order=long_order, gateway=long_gw)
        await self._persist_failed_half_open(opp=opp, pid=pid)
        await self._notifier.send(
            severity=Severity.ERROR,
            message=(
                f"HALF-OPEN: {opp.symbol} LONG filled on {opp.pair.long_exchange} ({quantity.value}), "
                f"no SHORT ({why}), AND rollback also failed. "
                f"Manual intervention required."
            ),
        )
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)
        position.mark_failed(occurred_at=self._clock.now())
        return HalfOpen(
            position=position,
            long_result=long_res,
            short_result=short_res,
            rollback_result=rollback_res,
        )

    async def _trim_long_excess(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
        long_gw: ExchangeGateway,
        long_filled: Decimal,
        hedged: Decimal,
        long_res: OrderResult,
        short_res: OrderResult,
    ) -> OpenDecision | None:
        """Flatten the part of the long the short did not cover."""
        excess = long_filled - hedged
        long_f = self._symbol_filters.get(opp.pair.long_exchange, opp.symbol)
        trim_qty = long_f.floor_quantity(excess) if long_f is not None else excess
        if trim_qty <= 0:
            logger.warning(
                "entry_hedge_residual_dust",
                symbol=str(opp.symbol),
                exchange=str(opp.pair.long_exchange),
                excess=str(excess),
                hint="below one lot step on the long venue; recorded at the hedged size",
            )
            return None
        if trim_qty != excess:  # pragma: no cover - sub-step remainder logging; grid arithmetic only
            logger.warning(
                "entry_hedge_residual_dust",
                symbol=str(opp.symbol),
                exchange=str(opp.pair.long_exchange),
                excess=str(excess - trim_qty),
                hint="sub-step remainder after the trim; recorded at the hedged size",
            )

        trim_order = Order.new_pending(
            leg_role=LegRole.ROLLBACK_LONG,
            exchange=opp.pair.long_exchange,
            symbol=opp.symbol,
            side=Side.SHORT,
            order_type="market",
            quantity=Quantity(trim_qty),
            limit_price=None,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.long_price,
        )
        await self._persist_order(trim_order)
        logger.info(
            "entry_excess_trim_pending",
            order_id=trim_order.id.value,
            position_id=pid.value,
            symbol=str(opp.symbol),
            exchange=str(opp.pair.long_exchange),
            long_filled=str(long_filled),
            hedged=str(hedged),
            trim=str(trim_qty),
        )
        trim_req = OrderRequest(
            symbol=opp.symbol,
            exchange=opp.pair.long_exchange,
            side=Side.SHORT,
            quantity=Quantity(trim_qty),
            order_type=OrderType.MARKET,
            client_order_id=trim_order.client_order_id,
            reduce_only=True,
        )
        try:
            trim_res = await long_gw.place_order(trim_req)
        except Exception as exc:
            logger.error(
                "entry_excess_trim_transport_error",
                order_id=trim_order.id.value,
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            trim_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(trim_order)
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"trim transport error after both legs filled ({type(exc).__name__})",
            )

        await self._record_order_result(trim_order, trim_res)
        if trim_res.is_filled:
            await self._reconcile_order_fees(order=trim_order, gateway=long_gw)
            logger.info(
                "entry_excess_trimmed",
                order_id=trim_order.id.value,
                symbol=str(opp.symbol),
                exchange=str(opp.pair.long_exchange),
                trim=str(trim_qty),
                fill_price=str(trim_res.fill_price.value) if trim_res.fill_price is not None else None,
            )
            return None

        # The venue refused to flatten the excess: both legs are open at
        # unequal sizes and nothing the bot can express fixes that now.
        await self._persist_failed_half_open(opp=opp, pid=pid)
        await self._notifier.send(
            severity=Severity.ERROR,
            message=(
                f"HALF-OPEN: {opp.symbol} LONG {long_filled} on {opp.pair.long_exchange} against "
                f"SHORT {hedged} on {opp.pair.short_exchange}; trimming the {trim_qty} excess was refused "
                f"({trim_res.status.value}). Manual intervention required."
            ),
        )
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)
        position.mark_failed(occurred_at=self._clock.now())
        return HalfOpen(
            position=position,
            long_result=long_res,
            short_result=short_res,
            rollback_result=trim_res,
        )

    async def _handle_unknown_on_open(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
        reason: str,
    ) -> OpenUnknown:
        """Persist a Position in UNKNOWN state and alert operator."""
        now = self._clock.now()
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)
        position.mark_unknown(occurred_at=now)
        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            await uow.commit()

        await self._notifier.send(
            severity=Severity.ERROR,
            message=(
                f"UNKNOWN position on {opp.symbol}: {reason}. "
                f"Bot may have dangling legs on "
                f"{opp.pair.long_exchange} / {opp.pair.short_exchange}. "
                f"Halt trading this symbol and verify exchange state manually."
            ),
        )
        logger.error(
            "position_unknown",
            position_id=pid.value,
            symbol=str(opp.symbol),
            long_exchange=str(opp.pair.long_exchange),
            short_exchange=str(opp.pair.short_exchange),
            reason=reason,
        )
        return OpenUnknown(position=position, reason=reason)

    async def _finalize(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
        quantity: Quantity,
        long_res: OrderResult,
        short_res: OrderResult,
        long_order: Order,
        short_order: Order,
        long_leverage: Decimal,
        short_leverage: Decimal,
        request_entry_slippage: SlippagePct,
    ) -> OpenDecision:
        """Both legs filled: build aggregate, persist, commit, emit events."""
        now = self._clock.now()
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)

        if long_res.fill_price is None:  # pragma: no cover - invariant guard; gateway always sets fill_price on FILLED
            raise RuntimeError("long leg FILLED but fill_price is None")
        long_fill = LegFill(
            exchange=opp.pair.long_exchange.name,
            side=Side.LONG,
            quantity=quantity,  # positive
            price=long_res.fill_price,
            exchange_order_id=long_res.exchange_order_id,
            # The reference price is the mid quote captured during scan
            # (PairStats.long_price). Persisting it on the leg means
            # BotQueryService can show entry slippage on /positions across
            # restarts; the trading path itself never reads this.
            reference_price=opp.stats.long_price,
            leverage=long_leverage,
        )

        if (
            short_res.fill_price is None
        ):  # pragma: no cover - invariant guard; gateway always sets fill_price on FILLED
            raise RuntimeError("short leg FILLED but fill_price is None")
        short_fill = LegFill(
            exchange=opp.pair.short_exchange.name,
            side=Side.SHORT,
            quantity=Quantity(-quantity.value),  # negative
            price=short_res.fill_price,
            exchange_order_id=short_res.exchange_order_id,
            reference_price=opp.stats.short_price,
            leverage=short_leverage,
        )

        position.open(
            long_fill=long_fill,
            short_fill=short_fill,
            entry_slippage=request_entry_slippage,
            occurred_at=now,
        )

        # v8: Entry fees come from the per-order reconciled values (set by
        # _reconcile_order_fees just before this finalize call). If
        # reconciliation succeeded, both legs carry EXCHANGE fees; if it
        # failed, they carry DEFAULT estimates from FeeProvider - either way,
        # the sum is correct for the position.
        entry_fees = long_order.fees_paid + short_order.fees_paid
        if entry_fees.amount != 0:  # pragma: no cover - entry-fees record branch
            position.record_fees(amount=entry_fees, occurred_at=now)

        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            await uow.commit()

        # Execution slippage. Now that reference prices are persisted on each
        # LegFill, the PnL number is just a lookup.
        long_slip_pct = position.entry_slippage_long_pct() or Decimal(0)
        short_slip_pct = position.entry_slippage_short_pct() or Decimal(0)
        slip_pnl = position.entry_slippage_pnl_usd()
        slip_pnl_usd = slip_pnl.amount if slip_pnl is not None else Decimal(0)

        logger.info(
            "position_opened",
            position_id=pid.value,
            symbol=str(opp.symbol),
            long_fill_price=str(long_res.fill_price.value),
            short_fill_price=str(short_res.fill_price.value),
            long_ref_price=str(opp.stats.long_price.value),
            short_ref_price=str(opp.stats.short_price.value),
            long_slippage_pct=f"{long_slip_pct:+.4f}",
            short_slippage_pct=f"{short_slip_pct:+.4f}",
            slippage_pnl_usd=f"{slip_pnl_usd:+.4f}",
            quantity=str(quantity.value),
            entry_fees=str(entry_fees.amount),
            long_fee_source=long_order.fees_source.value,
            short_fee_source=short_order.fees_source.value,
        )

        # Dispatch events after commit.
        events = position.pull_events()
        if events:  # pragma: no cover - non-empty-events publish branch
            await self._event_bus.publish(events)

        return Opened(position=position)

    async def _persist_failed_half_open(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
    ) -> None:
        """Save a FAILED position record for the deterministic HALF-OPEN case. (Used when we KNOW the
        leg state: LONG filled, SHORT rejected, rollback also rejected.)
        """
        now = self._clock.now()
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)
        position.mark_failed(occurred_at=now)
        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            await uow.commit()

    # Order persistence helpers

    async def _persist_order(self, order: Order) -> None:
        """Save an order record in its own UoW (one-commit wrapper)."""
        async with self._uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

    async def _record_order_result(self, order: Order, result: OrderResult) -> None:
        """Transition an order based on a deterministic gateway response."""
        now = self._clock.now()
        if result.status is OrderStatus.FILLED:
            if result.fill_price is None:  # pragma: no cover - invariant guard
                raise RuntimeError(f"OrderResult.status=FILLED but fill_price is None for order {order.id}")
            order.mark_filled(
                exchange_order_id=result.exchange_order_id or "",
                fill_price=result.fill_price,
                filled_quantity=result.filled_quantity,
                fees_paid=result.fees_paid,
                occurred_at=result.filled_at or now,
            )
            logger.info(
                "order_filled",
                order_id=order.id.value,
                exchange_order_id=result.exchange_order_id,
                fill_price=str(result.fill_price.value),
                filled_quantity=str(result.filled_quantity.value),
                fees_paid=str(result.fees_paid.amount),
            )
            # Visibility log: the gateway returned a FILLED order with fees=0.
            # Today this is expected and not necessarily a bug - Aster doesn't
            # include fees in order responses (they live in
            # /fapi/v3/userTrades), and Binance MARKET orders often respond
            # before fee bookkeeping is finalised, so the initial `fees`/`fee`
            # fields are empty.
            if (  # pragma: no cover - fees==0 diagnostic; live-only Aster/Binance behaviour
                result.fees_paid.amount == 0
                and result.filled_quantity is not None
                and result.filled_quantity.value > 0
            ):
                logger.info(
                    "order_fees_unknown",
                    order_id=order.id.value,
                    exchange=str(order.exchange),
                    symbol=str(order.symbol),
                    note="gateway returned fees=0 on FILLED; position-level fees still correct via FeeProvider",
                )
        elif result.status is OrderStatus.PARTIALLY_FILLED or (
            # A gateway that reports a partially-filled-then-cancelled IOC
            # under the venue's own word (edgeX keeps CANCELLED, and any venue
            # onboarded later may do the same) still filled part of the leg.
            result.status is OrderStatus.CANCELLED and _filled_qty(result) > 0
        ):
            if result.fill_price is None:  # pragma: no cover - _filled_qty already guarantees a price
                raise RuntimeError(f"OrderResult.status=PARTIALLY_FILLED but fill_price is None for order {order.id}")
            if order.state is OrderState.PENDING:  # pragma: no branch - a fresh entry order is always PENDING here
                order.mark_submitted(
                    exchange_order_id=result.exchange_order_id or "",
                    occurred_at=result.filled_at or now,
                )
            order.mark_partial(
                exchange_order_id=result.exchange_order_id or "",
                fill_price=result.fill_price,
                filled_quantity=result.filled_quantity,
                fees_paid=result.fees_paid,
                occurred_at=result.filled_at or now,
            )
            logger.warning(
                "order_partial",
                order_id=order.id.value,
                filled_quantity=str(result.filled_quantity.value),
                requested_quantity=str(order.quantity.value),
            )
        elif result.status is OrderStatus.CANCELLED:
            # An IOC the venue accepted and cancelled with NOTHING filled the
            # order reached the book and found nothing inside its price.
            # Distinct from REJECTED - the venue did not refuse the order; the
            # cancelled-with-fills case went to the partial branch above.
            if order.state is OrderState.PENDING:  # pragma: no branch - a fresh entry order is always PENDING here
                order.mark_submitted(
                    exchange_order_id=result.exchange_order_id or "",
                    occurred_at=now,
                )
            order.mark_cancelled(
                occurred_at=now,
                error_code="cancelled_unfilled",
                error_message=result.reject_detail or "venue cancelled the order with nothing filled",
            )
            logger.warning(
                "order_cancelled_unfilled",
                order_id=order.id.value,
                detail=result.reject_detail,
            )
        else:  # REJECTED or FAILED (deterministic exchange-side no)  # pragma: no cover - live-only rejection path
            order.mark_rejected(
                error_code=result.status.value,
                # Venue's own text when the gateway captured it - "invalid
                # margin mode", "position-opening has been restricted" -
                # otherwise the generic status. Persisted so forensics don't
                # depend on log retention.
                error_message=result.reject_detail or f"gateway returned status={result.status.value}",
                occurred_at=now,
            )
            logger.warning(
                "order_rejected",
                order_id=order.id.value,
                status=result.status.value,
                detail=result.reject_detail,
            )
        await self._persist_order(order)

    async def _maker_executor_halted(self) -> bool:
        if self._maker_halt_switch is None:
            return False
        return await self._maker_halt_switch.is_halted()

    async def _open_via_executor(
        self,
        *,
        opp: ScoredOpportunity,
        pair: Any,
        pid: PositionId,
        rounded_quantity: Quantity,
        long_gw: ExchangeGateway,
        short_gw: ExchangeGateway,
        long_leverage: Decimal,
        short_leverage: Decimal,
    ) -> OpenDecision:
        assert self._executor is not None
        assert self._maker_config is not None

        # Persist PENDING orders so we have a paper trail even if the executor
        # errors mid-flight. order_type="limit" since the executor's plan is
        # maker-first; if the plan downgrades to MARKET (kill-switch /
        # fallback) we update the entity at fill time. limit_price is set after
        # the first quote inside the executor - we don't know it here, leave
        # None.
        long_order = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=pair.long_exchange,
            symbol=opp.symbol,
            side=Side.LONG,
            order_type="limit",
            quantity=rounded_quantity,
            limit_price=None,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.long_price,
        )
        short_order = Order.new_pending(
            leg_role=LegRole.OPEN_SHORT,
            exchange=pair.short_exchange,
            symbol=opp.symbol,
            side=Side.SHORT,
            order_type="limit",
            quantity=rounded_quantity,
            limit_price=None,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.short_price,
        )
        await self._persist_order(long_order)
        await self._persist_order(short_order)

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=opp.symbol,
            exchange=pair.long_exchange,
            quantity=rounded_quantity,
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=opp.symbol,
            exchange=pair.short_exchange,
            quantity=rounded_quantity,
        )

        try:
            long_res, short_res = await self._executor.execute_paired(long_spec, short_spec, self._maker_config)
        except Exception as exc:
            # Executor-level failure before either leg got a definitive
            # outcome. Mark both UNKNOWN and let reconciliation resolve.
            logger.error(
                "executor_paired_error",
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            now = self._clock.now()
            long_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=now,
            )
            short_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=now,
            )
            await self._persist_order(long_order)
            await self._persist_order(short_order)
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"executor transport error ({type(exc).__name__})",
            )

        # Persist per-fill records first so the Order's aggregate
        # filled_quantity (set below via apply_executor_result) is consistent
        # with the order_fills sum at every point in time.
        await self._persist_executor_fills(long_order, long_res)
        await self._persist_executor_fills(short_order, short_res)

        # Map executor results to Order entity transitions.
        long_status_class = await self._apply_executor_result(long_order, long_res)
        short_status_class = await self._apply_executor_result(short_order, short_res)

        # Convert to synthetic OrderResults so the existing finalize/ rollback
        # paths can be reused.
        long_or = _result_from_leg_result(long_order, long_res, pair.long_exchange, opp.symbol)
        short_or = _result_from_leg_result(short_order, short_res, pair.short_exchange, opp.symbol)

        if long_status_class == "transport" or short_status_class == "transport":
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"executor transport ({long_status_class}/{short_status_class})",
            )

        long_ok = long_res.outcome == "filled"
        short_ok = short_res.outcome == "filled"

        if long_ok and short_ok:
            entry_slippage = SlippagePct.zero()
            return await self._finalize(
                opp=opp,
                pid=pid,
                quantity=rounded_quantity,
                long_res=long_or,
                short_res=short_or,
                long_order=long_order,
                short_order=short_order,
                long_leverage=long_leverage,
                short_leverage=short_leverage,
                request_entry_slippage=entry_slippage,
            )

        if long_ok and not short_ok:
            return await self._rollback_long(
                opp=opp,
                pid=pid,
                quantity=rounded_quantity,
                long_gw=long_gw,
                long_order=long_order,
                long_res=long_or,
                short_res=short_or,
                why=f"{pair.short_exchange} refused the SHORT leg ({short_or.status.value})",
                failed_exchange=pair.short_exchange,
            )

        if short_ok and not long_ok:
            # Mirror of _rollback_long for the unusual case where SHORT filled
            # first but LONG failed. Same shape; sells the long- side exposure
            # on the short exchange.
            return await self._rollback_short(
                opp=opp,
                pid=pid,
                quantity=rounded_quantity,
                short_gw=short_gw,
                short_order=short_order,
                long_res=long_or,
                short_res=short_or,
            )

        # Both failed deterministically - clean reject.
        return Rejected(
            reason=f"both legs failed (long={long_res.error}, short={short_res.error})",
            rejection=RejectionReason.LEG_OPEN_REJECTED,
            failed_exchanges=(pair.long_exchange.name, pair.short_exchange.name),
        )

    async def _apply_executor_result(
        self,
        order: Order,
        result: LegExecutionResult,
    ) -> str:
        """Map LegExecutionResult -> Order state transition."""
        now = self._clock.now()
        if result.outcome == "filled":
            # Pick the weighted-average fill price from fills.
            total_qty = result.total_filled_qty
            if total_qty <= 0 or not result.fills:  # pragma: no cover - filled outcome guarantees fills
                order.mark_failed(
                    error_code="filled_but_no_fills",
                    error_message="executor reported filled but produced no fill events",
                    occurred_at=now,
                )
                await self._persist_order(order)
                return "rejected"
            weighted = sum(f.price * f.qty for f in result.fills) / total_qty
            # `result.exchange_order_id` is the unsuffixed venue id.
            exch_oid = result.exchange_order_id or (result.fills[0].exchange_fill_id if result.fills else "")
            order.mark_submitted(
                exchange_order_id=exch_oid,
                occurred_at=now,
            )
            order.mark_filled(
                exchange_order_id=exch_oid,
                fill_price=Price(weighted),
                filled_quantity=Quantity(total_qty),
                fees_paid=Money(result.total_fees_usd),
                occurred_at=now,
                # Per-fill fees come directly from the executor's synthesised
                # FillEvents - they're inline-with-the-fill, not a post-hoc
                # /userTrades reconcile. INLINE provenance so
                # apply_reconciled_fees can later overwrite with the
                # authoritative EXCHANGE figure if the reconciler runs.
                fees_source=FeeSource.INLINE,
            )
            await self._persist_order(order)
            return "filled"

        # Reaches here for outcome=failed / partially_filled (the executor
        # doesn't emit other terminal outcomes).
        err = (result.error or "").lower()
        if "transport_error" in err:
            order.mark_unknown(
                error_code="executor_transport",
                error_message=err[:1000],
                occurred_at=now,
            )
            await self._persist_order(order)
            return "transport"

        order.mark_rejected(
            error_code="executor_failed",
            error_message=err[:1000] or f"outcome={result.outcome}",
            occurred_at=now,
        )
        await self._persist_order(order)
        return "rejected"

    async def _persist_executor_fills(
        self,
        order: Order,
        result: LegExecutionResult,
    ) -> None:
        """Write each FillEvent to the order_fills table."""
        if not result.fills:
            return
        async with self._uow_factory() as uow:
            for fe in result.fills:
                await uow.order_fills.record_fill(
                    OrderFill(
                        id=OrderFillId.new(),
                        order_id=order.id,
                        price=fe.price,
                        qty=fe.qty,
                        fee_usd=fe.fee_usd,
                        fee_currency=fe.fee_currency,
                        is_maker=fe.is_maker,
                        exchange_fill_id=fe.exchange_fill_id,
                        filled_at=fe.ts,
                        created_at=self._clock.now(),
                    )
                )
            await uow.commit()

    async def _rollback_short(
        self,
        *,
        opp: ScoredOpportunity,
        pid: PositionId,
        quantity: Quantity,
        short_gw: ExchangeGateway,
        short_order: Order,
        long_res: OrderResult,
        short_res: OrderResult,
    ) -> OpenDecision:
        """Mirror of `_rollback_long` for the executor path where the SHORT leg filled but LONG did
        not.
        """
        rollback_order = Order.new_pending(
            leg_role=LegRole.ROLLBACK_SHORT,
            exchange=opp.pair.short_exchange,
            symbol=opp.symbol,
            side=Side.LONG,  # buy back to flatten the short
            order_type="market",
            quantity=quantity,
            limit_price=None,
            position_id=pid,
            created_at=self._clock.now(),
            reference_price=opp.stats.short_price,
        )
        await self._persist_order(rollback_order)
        unwind_req = OrderRequest(
            symbol=opp.symbol,
            exchange=opp.pair.short_exchange,
            side=Side.LONG,
            quantity=quantity,
            order_type=OrderType.MARKET,
            client_order_id=rollback_order.client_order_id,
            reduce_only=True,
        )
        try:
            rollback_res = await short_gw.place_order(unwind_req)
        except Exception as exc:  # pragma: no cover - rollback transport error; live-only edge
            logger.error(
                "rollback_short_transport_error",
                order_id=rollback_order.id.value,
                exc_type=type(exc).__name__,
            )
            rollback_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(rollback_order)
            return await self._handle_unknown_on_open(
                opp=opp,
                pid=pid,
                reason=f"rollback_short transport error ({type(exc).__name__})",
            )

        await self._record_order_result(rollback_order, rollback_res)
        if rollback_res.is_filled:
            await self._reconcile_order_fees(order=short_order, gateway=short_gw)
            await self._reconcile_order_fees(order=rollback_order, gateway=short_gw)
            await self._notifier.send(
                severity=Severity.WARNING,
                message=(
                    f"Opened {opp.symbol} SHORT on {opp.pair.short_exchange}, "
                    f"LONG on {opp.pair.long_exchange} failed ({long_res.status.value}), "
                    f"SHORT leg unwound successfully."
                ),
            )
            return Rejected(
                reason=f"long leg failed ({long_res.status.value}); short rolled back",
                rejection=RejectionReason.LEG_OPEN_REJECTED,
                failed_exchanges=(opp.pair.long_exchange.name,),
            )

        # Rollback failed -> half-open with naked short. Same as the long
        # mirror: the short is a real fill on a FAILED position.
        await self._reconcile_order_fees(order=short_order, gateway=short_gw)  # pragma: no cover - live-only
        await self._persist_failed_half_open(
            opp=opp, pid=pid
        )  # pragma: no cover - half-open from rollback_short; live-only
        position = Position(id=pid, symbol=opp.symbol, pair=opp.pair)  # pragma: no cover
        position.mark_failed(occurred_at=self._clock.now())  # pragma: no cover
        return HalfOpen(  # pragma: no cover
            position=position,
            long_result=long_res,
            short_result=short_res,
            rollback_result=rollback_res,
        )

    async def _reconcile_order_fees(
        self,
        *,
        order: Order,
        gateway: ExchangeGateway,
    ) -> None:
        await reconcile_order_fees(
            order=order,
            gateway=gateway,
            fee_provider=self._fee_provider,
            clock=self._clock,
            persist_order=self._persist_order,
        )

    async def _prefill_basis_check(
        self,
        *,
        opp: ScoredOpportunity,
        long_gw: ExchangeGateway,
        short_gw: ExchangeGateway,
    ) -> Rejected | None:
        """Re-quote both legs and reject if basis has deteriorated."""
        try:
            long_quote = await long_gw.get_quote(opp.symbol)
            short_quote = await short_gw.get_quote(opp.symbol)
        except Exception as exc:
            # Don't block the open on a quote failure; degrade gracefully. The
            # scan-time filter already authorized this entry.
            logger.warning(
                "prefill_quote_failed",
                symbol=str(opp.symbol),
                exc_type=type(exc).__name__,
                error=str(exc)[:300],
            )
            return None

        long_mid = long_quote.mid.value
        short_mid = short_quote.mid.value
        if long_mid <= 0 or short_mid <= 0:  # pragma: no cover - quote-validity guard; live-only edge case
            logger.warning(
                "prefill_quote_invalid",
                symbol=str(opp.symbol),
                long_mid=str(long_mid),
                short_mid=str(short_mid),
            )
            return None

        mid = (long_mid + short_mid) / Decimal(2)
        fresh_basis = (short_mid - long_mid) / mid
        scan_basis = opp.stats.entry_basis.fraction

        # Deterioration: fresh basis is MORE NEGATIVE than scan basis by more
        # than the tolerance. (entry_basis sign convention: less-negative is
        # better; a less-negative scan basis going to more-negative fresh basis
        # means market moved against us.)
        deterioration = scan_basis - fresh_basis  # positive when worse

        logger.info(
            "prefill_basis_check",
            symbol=str(opp.symbol),
            scan_basis_pct=f"{scan_basis * 100:.4f}",
            fresh_basis_pct=f"{fresh_basis * 100:.4f}",
            deterioration_pct=f"{deterioration * 100:.4f}",
            tolerance_pct=f"{self._max_basis_deterioration * 100:.4f}",
        )

        if deterioration > self._max_basis_deterioration:
            return Rejected(
                reason=(
                    f"basis deteriorated from {scan_basis * 100:.3f}% to "
                    f"{fresh_basis * 100:.3f}% between scan and fill "
                    f"(deterioration {deterioration * 100:.3f}% > "
                    f"tolerance {self._max_basis_deterioration * 100:.3f}%)"
                ),
                rejection=RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED,
            )
        return None

    async def _maybe_request_funding(self, margin: MarginCheck | None, symbol: Symbol) -> None:
        """Fire-and-forget: submit one FundingRequest per unsafe exchange."""
        if self._funding is None or self._funding_amount <= 0 or margin is None:
            return
        free_by_venue = {
            s.exchange: (s.balance.free_margin.amount if s.balance is not None else None)
            for s in margin.per_exchange
            if not s.safe
        }
        await self._submit_funding(
            free_by_venue=free_by_venue,
            symbol=symbol,
            # Both legs, the safe one included: it is the venue a lender would
            # otherwise drain to fund its own sibling.
            entry_venues=tuple(s.exchange for s in margin.per_exchange),
        )

    async def request_funding_for_venues(
        self,
        *,
        venue_free: Mapping[Exchange, Decimal | None],
        symbol: Symbol,
        entry_venues: tuple[Exchange, ...] = (),
    ) -> None:
        """Public funding entry point for callers that already know which venues are starved (mapped to
        each venue's current free margin, or None if it couldn't be read).
        """
        if self._funding is None or self._funding_amount <= 0:
            return
        await self._submit_funding(free_by_venue=venue_free, symbol=symbol, entry_venues=entry_venues)

    # Top-ups overshoot the target by this much.
    _FUNDING_TARGET_HEADROOM = Decimal("5")

    def _funding_amount_for(self, free: Decimal | None) -> Decimal:
        """Deficit-aware top-up size: fund the venue UP TO ``_funding_target`` plus a small headroom
        (see ``_FUNDING_TARGET_HEADROOM``), never below ``_funding_amount`` (a floor that avoids
        fee-dominated dust transfers). When no target is configured or the venue's free margin
        couldn't be read, fall back to the flat floor amount (legacy behaviour).
        """
        if self._funding_target is None or free is None:
            return self._funding_amount
        return max(self._funding_target + self._FUNDING_TARGET_HEADROOM - free, self._funding_amount)

    async def _submit_funding(
        self,
        *,
        free_by_venue: Mapping[Exchange, Decimal | None],
        symbol: Symbol,
        entry_venues: tuple[Exchange, ...] = (),
    ) -> None:
        """Submit one idempotent, deficit-aware FundingRequest per venue."""
        if self._funding is None:  # pragma: no cover - type-narrowing; both callers already guard
            return
        # HOURLY (not daily) idempotency bucket. The intake dedups on this key
        # and a REJECTED intent is terminal, so a daily bucket meant a venue
        # whose funding failed once -- e.g. insufficient_reservable while the
        # reservable source was momentarily drained -- was never retried for the
        # rest of the UTC day, even after capital freed up.
        time_bucket = self._clock.now().strftime("%Y%m%d%H")
        for exchange, free in free_by_venue.items():
            venue = exchange.name.lower()
            amount = self._funding_amount_for(free)
            currency = self._funding_currency_by_venue.get(venue, self._funding_currency)
            request = FundingRequest(
                idempotency_key=f"bot-fund:{venue}:{time_bucket}",
                dest_exchange=exchange,
                currency=currency,
                amount=amount,
                ref=f"open:{symbol}",
                entry_venues=entry_venues,
            )
            try:
                await self._funding.submit(request)
            except Exception:
                logger.exception(
                    "funding_intent_submit_failed",
                    venue=venue,
                    amount=str(amount),
                    symbol=str(symbol),
                )
            else:
                logger.info(
                    "funding_intent_submitted",
                    venue=venue,
                    amount=str(amount),
                    free=str(free) if free is not None else None,
                    target=str(self._funding_target) if self._funding_target is not None else None,
                    currency=currency,
                    symbol=str(symbol),
                    key=request.idempotency_key,
                )

    async def _setup_leverage(
        self,
        *,
        long_gw: ExchangeGateway,
        short_gw: ExchangeGateway,
        symbol: Symbol,
    ) -> Rejected | tuple[Decimal, Decimal]:
        """Set leverage and margin mode on both legs before order placement."""
        accepted: dict[str, Decimal] = {}
        for gw, role in ((long_gw, "long"), (short_gw, "short")):
            try:
                result = await gw.set_leverage(
                    symbol=symbol,
                    leverage=self._target_leverage,
                    margin_mode=self._margin_mode,
                )
            except Exception as exc:  # pragma: no cover - leverage-setup transport error; live-only
                logger.warning(
                    "leverage_transport_error",
                    symbol=str(symbol),
                    exchange=str(gw.exchange),
                    leg_role=role,
                    requested=self._target_leverage,
                    exc_type=type(exc).__name__,
                    error=repr(exc)[:200],
                )
                return Rejected(
                    reason=f"leverage transport error on {gw.exchange}: {exc!s}"[:300],
                    rejection=RejectionReason.LEVERAGE_SETUP_FAILED,
                )
            if not result.ok:
                logger.warning(
                    "leverage_rejected",
                    symbol=str(symbol),
                    exchange=str(gw.exchange),
                    leg_role=role,
                    requested=result.requested,
                    accepted=result.accepted,
                    error=result.error,
                )
                return Rejected(
                    reason=f"leverage setup failed on {gw.exchange}: {result.error}",
                    rejection=RejectionReason.LEVERAGE_SETUP_FAILED,
                )
            if result.capped:  # pragma: no cover - capped-leverage warning; live-only
                logger.warning(
                    "leverage_capped",
                    symbol=str(symbol),
                    exchange=str(gw.exchange),
                    leg_role=role,
                    requested=result.requested,
                    accepted=result.accepted,
                )
            accepted[role] = Decimal(str(result.accepted))
        # Actual per-leg leverage the exchange set - threaded onto the LegFills
        # so the pre_liq / isolated-margin math uses real leverage (defect-1).
        return (accepted["long"], accepted["short"])

    async def _price_leg(
        self,
        *,
        gw: ExchangeGateway,
        exchange: Exchange,
        symbol: Symbol,
        side: Side,
    ) -> _LegPricing | Rejected:
        """Price one entry leg."""
        if self._entry_price_caps is None:
            return _LegPricing()
        cap_bps = self._entry_price_caps.get(exchange)
        if cap_bps is None:
            logger.error("entry_price_cap_missing", exchange=str(exchange), symbol=str(symbol))
            return Rejected(
                reason=f"{ENTRY_PRICE_CAP_NO_QUOTE}: no price cap configured for {exchange}",
                rejection=RejectionReason.EXCHANGE_UNAVAILABLE,
            )
        try:
            quote: MarketQuote = await gw.get_quote(symbol)
        except Exception as exc:
            logger.warning(
                "entry_price_cap_quote_failed",
                exchange=str(exchange),
                symbol=str(symbol),
                exc_type=type(exc).__name__,
                error=str(exc)[:300],
            )
            return Rejected(
                reason=f"{ENTRY_PRICE_CAP_NO_QUOTE}: {exchange} could not be quoted ({type(exc).__name__})",
                rejection=RejectionReason.EXCHANGE_UNAVAILABLE,
            )
        mid = quote.mid.value
        fraction = cap_bps / Decimal(10000)
        cap = mid * (Decimal(1) + fraction) if side is Side.LONG else mid * (Decimal(1) - fraction)
        logger.info(
            "entry_leg_capped",
            exchange=str(exchange),
            symbol=str(symbol),
            side=side.value,
            bid=str(quote.bid.value),
            ask=str(quote.ask.value),
            mid=str(mid),
            cap_bps=str(cap_bps),
            cap_price=str(cap),
        )
        return _LegPricing(limit_price=Price(cap), mid=quote.mid, cap_bps=cap_bps)

    def _hedge_quantity(self, *, opp: ScoredOpportunity, long_filled: Decimal) -> tuple[Decimal, bool]:
        """Size the short to what the long actually got, on the short venue's lot grid. Returns
        (quantity, too_small): `too_small` when the grid-floored quantity is below the short venue's
        minimum.
        """
        short_f = self._symbol_filters.get(opp.pair.short_exchange, opp.symbol)
        if short_f is None:  # pragma: no cover - _apply_symbol_filters already refused a missing filter
            return long_filled, False
        qty = short_f.floor_quantity(long_filled)
        return qty, qty <= 0 or not short_f.quantity_passes(qty)

    def _apply_symbol_filters(
        self,
        *,
        opp: ScoredOpportunity,
        raw_quantity: Quantity,
    ) -> tuple[Quantity, Rejected | None]:
        """Apply LOT_SIZE filters (stepSize + minQty) across both legs."""
        pair = opp.pair
        long_f = self._symbol_filters.get(pair.long_exchange, opp.symbol)
        short_f = self._symbol_filters.get(pair.short_exchange, opp.symbol)

        if (
            long_f is None or short_f is None
        ):  # pragma: no cover - filter-load guard; covered by NullSymbolFiltersProvider tests
            missing = [
                str(x)
                for x, f in (
                    (pair.long_exchange, long_f),
                    (pair.short_exchange, short_f),
                )
                if f is None
            ]
            return raw_quantity, Rejected(
                reason=(f"no symbol filters loaded for {opp.symbol} on {', '.join(missing)}"),
                rejection=RejectionReason.EXCHANGE_UNAVAILABLE,
            )

        # Tradability check before any further work. Reads tradable off the
        # SymbolFilters value object loaded by symbol_filters_loaders -- for
        # Aster from /fapi/v3/exchangeInfo.symbols[].status, for Binance/OKX
        # from CCXT's unified `market.active` (which CCXT itself derives from
        # the same status fields).
        not_tradable_legs = [
            str(x)
            for x, f in (
                (pair.long_exchange, long_f),
                (pair.short_exchange, short_f),
            )
            if not f.tradable
        ]
        if not_tradable_legs:  # pragma: no cover - SETTLING-symbol guard; live-only race condition
            return raw_quantity, Rejected(
                reason=(f"symbol {opp.symbol} not in TRADING status on {', '.join(not_tradable_legs)}"),
                rejection=RejectionReason.SYMBOL_NOT_TRADABLE,
            )

        combined = combine_restrictive(long_f, short_f)

        # Cap to the MARKET-order max_qty before flooring to step, so the
        # result is both <= cap and step-aligned.
        capped_val = combined.cap_quantity(raw_quantity.value)
        rounded_val = combined.floor_quantity(capped_val)

        if not combined.quantity_passes(
            rounded_val
        ):  # pragma: no cover - LOT_SIZE rejection; covered by symbol_filters tests
            return raw_quantity, Rejected(
                reason=(
                    f"quantity {rounded_val} < min_qty {combined.min_qty} "
                    f"after stepSize={combined.step_size} rounding / "
                    f"max_qty={combined.max_qty} cap "
                    f"(raw was {raw_quantity.value})"
                ),
                rejection=RejectionReason.QUANTITY_TOO_SMALL,
            )

        if capped_val != raw_quantity.value:
            logger.info(
                "quantity_capped",
                symbol=str(opp.symbol),
                long_exchange=str(pair.long_exchange),
                short_exchange=str(pair.short_exchange),
                raw_quantity=str(raw_quantity.value),
                max_qty=str(combined.max_qty),
                capped_quantity=str(rounded_val),
            )

        if rounded_val != raw_quantity.value:  # pragma: no cover - rounding-applied logging branch
            logger.info(
                "quantity_rounded",
                symbol=str(opp.symbol),
                long_exchange=str(pair.long_exchange),
                short_exchange=str(pair.short_exchange),
                raw_quantity=str(raw_quantity.value),
                rounded_quantity=str(rounded_val),
                step_size=str(combined.step_size),
            )

        return Quantity(rounded_val), None


# Helpers


async def reconcile_order_fees(
    *,
    order: Order,
    gateway: ExchangeGateway,
    fee_provider: FeeProvider,
    clock: Clock,
    persist_order: Callable[[Order], Awaitable[None]],
) -> None:
    """Replace the order's fees_paid with reconciled value from exchange."""
    # Skip orders that don't have fill data - no fees to reconcile.
    if order.fill_price is None or order.filled_quantity is None:  # pragma: no cover - guard for partial/failed orders
        return
    # Skip orders already authoritative from a prior reconciliation.
    if order.fees_source is FeeSource.EXCHANGE and order.fees_paid.amount > 0:  # pragma: no cover - idempotent skip
        return

    now = clock.now()
    placed_at_ms = int(order.created_at.timestamp() * 1000)

    # Step 1: try the exchange.
    fetched: Money | None = None
    try:
        fetched = await gateway.fetch_order_fees(
            symbol=order.symbol,
            client_order_id=order.client_order_id,
            exchange_order_id=order.exchange_order_id,
            placed_at_ms=placed_at_ms,
        )
    except Exception as exc:  # pragma: no cover - fee-reconciliation transport error fallback
        logger.warning(
            "fetch_order_fees_raised",
            order_id=order.id.value,
            client_order_id=order.client_order_id,
            exchange=str(order.exchange),
            exc_type=type(exc).__name__,
            error=repr(exc)[:200],
        )

    if fetched is not None:  # pragma: no cover - exchange-authoritative fee-reconciliation path; live-only
        applied = order.apply_reconciled_fees(
            fees_paid=fetched,
            source=FeeSource.EXCHANGE,
            occurred_at=now,
        )
        if applied:
            logger.info(
                "order_fees_reconciled",
                order_id=order.id.value,
                client_order_id=order.client_order_id,
                exchange=str(order.exchange),
                source=FeeSource.EXCHANGE.value,
                fees_paid=str(fetched.amount),
            )
            await persist_order(order)
        return

    # Step 2: fallback - estimate fees as taker_rate * notional. Uses the
    # actual fill data (filled_quantity, fill_price) so partial fills are
    # correctly costed.
    notional = order.fill_price.value * order.filled_quantity.value.copy_abs()
    try:
        schedule = fee_provider.get_fees(order.exchange)
        taker_rate = schedule.taker.fraction
        estimate = Money(notional * taker_rate)
    except Exception as exc:  # pragma: no cover - fee-provider failure (rare; static schedules)
        logger.warning(
            "fee_default_estimate_failed",
            order_id=order.id.value,
            exchange=str(order.exchange),
            error=repr(exc)[:200],
        )
        return

    applied = order.apply_reconciled_fees(
        fees_paid=estimate,
        source=FeeSource.DEFAULT,
        occurred_at=now,
    )
    if applied:  # pragma: no cover - DEFAULT fee-estimate logging branch (live-only)
        logger.info(
            "order_fees_default_estimate",
            order_id=order.id.value,
            client_order_id=order.client_order_id,
            exchange=str(order.exchange),
            source=FeeSource.DEFAULT.value,
            fees_paid=str(estimate.amount),
            notional=str(notional),
            taker_rate=str(taker_rate),
        )
        await persist_order(order)


def _result_from_leg_result(
    order: Order,
    leg_res: LegExecutionResult,
    exchange: Exchange,
    symbol: Symbol,
) -> OrderResult:
    """Synthesise an OrderResult from a LegExecutionResult."""
    from bot.application.dto.order import OrderRequest, OrderStatus, OrderType

    if leg_res.outcome == "filled" and leg_res.fills:
        weighted = sum(f.price * f.qty for f in leg_res.fills) / leg_res.total_filled_qty
        return OrderResult(
            request=OrderRequest(
                symbol=symbol,
                exchange=exchange,
                side=leg_res.leg.side,
                quantity=leg_res.leg.quantity,
                order_type=OrderType.LIMIT,
                limit_price=Price(weighted),
            ),
            status=OrderStatus.FILLED,
            fill_price=Price(weighted),
            filled_quantity=Quantity(leg_res.total_filled_qty),
            fees_paid=Money(leg_res.total_fees_usd),
            exchange_order_id=leg_res.exchange_order_id or leg_res.fills[0].exchange_fill_id,
            filled_at=leg_res.fills[-1].ts,
        )

    return OrderResult(
        request=OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=leg_res.leg.side,
            quantity=leg_res.leg.quantity,
            order_type=OrderType.MARKET,
        ),
        status=OrderStatus.REJECTED if leg_res.outcome == "failed" else OrderStatus.PARTIALLY_FILLED,
        fill_price=None,
        filled_quantity=Quantity(leg_res.total_filled_qty),
        fees_paid=Money(leg_res.total_fees_usd),
        exchange_order_id=None,
        filled_at=None,
        reject_detail=(leg_res.error or None) if leg_res.outcome == "failed" else None,
    )
