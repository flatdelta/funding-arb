from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRejectReason,
    OrderRequest,
    OrderResult,
    OrderSnapshot,
    OrderStatus,
    OrderType,
)
from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.executor import LegExecutionResult
from bot.application.services.maker_execution_policy import (
    ExecutionPlan,
    FillEvent,
    LegSpec,
    LegState,
    LegStatus,
    MakerCapabilities,
    MakerConfig,
    NextStepDecision,
    NextStepKind,
    Quote,
    decide_next_step,
    hedge_sync_override,
    plan_placement,
)
from bot.domain.value_objects.money import Money, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.profile import ExchangeProfile
from bot.infrastructure.exchanges.profiles import profile_for


logger = logging.getLogger(__name__)


# Internal runtime state


@dataclass
class _LegRuntime:
    """Mutable per-leg state carried through the executor's loop."""

    spec: LegSpec
    plan: ExecutionPlan
    started_at: datetime
    client_order_id: str
    status: LegStatus = LegStatus.PENDING
    fills: list[FillEvent] = field(default_factory=list)
    fallback_count: int = 0
    in_fallback: bool = False
    error: str | None = None
    # Raw venue-side id of the order currently on the wire. Tracked separately
    # from `FillEvent.exchange_fill_id` (which is suffixed `-{slice_no}`) -
    # funding/fee reconcile and fetch_order lookups require the unsuffixed
    # venue id, see LegExecutionResult docstring.
    exchange_order_id: str | None = None
    _observed_qty_current_order: Decimal = Decimal(0)
    _observed_fees_current_order: Decimal = Decimal(0)

    @property
    def is_terminal(self) -> bool:
        return self.status in (LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.FAILED)

    @property
    def cumulative_filled_qty(self) -> Decimal:
        return sum((f.qty for f in self.fills), start=Decimal(0))

    @property
    def cumulative_fees(self) -> Decimal:
        return sum((f.fee_usd for f in self.fills), start=Decimal(0))

    def reset_observation_baseline(self) -> None:
        self._observed_qty_current_order = Decimal(0)
        self._observed_fees_current_order = Decimal(0)

    def remaining_qty(self) -> Decimal:
        return max(Decimal(0), self.spec.quantity.value - self.cumulative_filled_qty)

    def to_leg_state(self, now: datetime) -> LegState:
        return LegState(
            fills=tuple(self.fills),
            elapsed_sec=(now - self.started_at).total_seconds(),
            plan=self.plan,
            status=self.status,
            requested_qty=self.spec.quantity.value,
        )

    def to_result(self) -> LegExecutionResult:
        if self.status is LegStatus.FAILED:
            outcome: str = "failed"
        elif self.cumulative_filled_qty >= self.spec.quantity.value:
            outcome = "filled"
        elif self.cumulative_filled_qty > 0:  # pragma: no cover - market fallback returns full qty in v1
            outcome = "partially_filled"
        else:  # pragma: no cover - defensive; runtime always reaches one of the above
            outcome = "failed"
        return LegExecutionResult(
            leg=self.spec,
            fills=tuple(self.fills),
            outcome=outcome,  # type: ignore[arg-type]  # narrowed by branches above
            fallback_count=self.fallback_count,
            total_filled_qty=self.cumulative_filled_qty,
            total_fees_usd=self.cumulative_fees,
            exchange_order_id=self.exchange_order_id,
            error=(self.error or "no_fills_no_error") if outcome == "failed" else None,
        )


# LiveExecutor


class LiveExecutor:
    """Maker-first executor against real exchange gateways."""

    def __init__(
        self,
        *,
        gateways: Mapping[Exchange, ExchangeGateway],
        clock: Clock,
        poll_interval_sec: float = 0.2,
    ) -> None:
        self._gateways = gateways
        self._clock = clock
        self._poll_interval_sec = poll_interval_sec

    # ExecutorPort

    async def execute_leg(
        self,
        spec: LegSpec,
        config: MakerConfig,
    ) -> LegExecutionResult:
        runtime = await self._initialise_leg(spec, config)
        await self._initial_placement(runtime, config)
        if not runtime.is_terminal:
            await self._run_leg_loop(runtime, config, get_sibling=None)
        return runtime.to_result()

    async def execute_paired(
        self,
        long_spec: LegSpec,
        short_spec: LegSpec,
        config: MakerConfig,
    ) -> tuple[LegExecutionResult, LegExecutionResult]:
        long_rt, short_rt = await asyncio.gather(
            self._initialise_leg(long_spec, config),
            self._initialise_leg(short_spec, config),
        )

        # Kick off both initial placements concurrently - minimises the window
        # between the two limits going on the book.
        await asyncio.gather(
            self._initial_placement(long_rt, config),
            self._initial_placement(short_rt, config),
        )

        # Each leg's loop reads the sibling's runtime state via a closure;
        # under asyncio the snapshot is consistent at every await point because
        # there's no preemption.
        def long_sees_sibling() -> LegState:
            return short_rt.to_leg_state(self._clock.now())

        def short_sees_sibling() -> LegState:
            return long_rt.to_leg_state(self._clock.now())

        await asyncio.gather(
            self._run_leg_loop(long_rt, config, get_sibling=long_sees_sibling),
            self._run_leg_loop(short_rt, config, get_sibling=short_sees_sibling),
        )
        return long_rt.to_result(), short_rt.to_result()

    # Initialisation

    async def _initialise_leg(self, spec: LegSpec, config: MakerConfig) -> _LegRuntime:
        gateway = self._gateway_for(spec.exchange)
        profile = profile_for(spec.exchange)
        caps = _caps_from_profile(profile)
        quote = _quote_from_market_quote(await gateway.get_quote(spec.symbol))
        plan = plan_placement(spec, quote, caps, config)
        return _LegRuntime(
            spec=spec,
            plan=plan,
            started_at=self._clock.now(),
            client_order_id=_mint_client_order_id(),
        )

    async def _initial_placement(self, runtime: _LegRuntime, config: MakerConfig) -> None:
        """Submit the leg's first order per the plan."""
        if runtime.plan.order_type == "market":
            await self._place_market_for_remainder(runtime, reason="kill_switch_or_plan")
            return

        gateway = self._gateway_for(runtime.spec.exchange)
        request = OrderRequest(
            symbol=runtime.spec.symbol,
            exchange=runtime.spec.exchange,
            side=runtime.spec.side,
            quantity=runtime.spec.quantity,
            order_type=OrderType.LIMIT,
            limit_price=runtime.plan.limit_price,
            client_order_id=runtime.client_order_id,
            reduce_only=runtime.spec.reduce_only,
            post_only=runtime.plan.post_only,
        )
        try:
            result = await gateway.place_order(request)
        except Exception as exc:
            runtime.status = LegStatus.FAILED
            runtime.error = f"limit_place_transport_error: {type(exc).__name__}: {exc!s}"
            logger.warning("live_executor_limit_place_failed: %s", runtime.error)
            return

        # Post-only would have crossed -> immediate taker fallback.
        if (
            result.status is OrderStatus.REJECTED
            and result.reject_reason is OrderRejectReason.WOULD_CROSS
            and runtime.plan.fallback_strategy == "market"
        ):
            await self._place_market_for_remainder(runtime, reason="post_only_would_cross")
            return

        # Other terminal rejection on the limit - fail the leg.
        if result.status in (OrderStatus.REJECTED, OrderStatus.FAILED):
            runtime.status = LegStatus.FAILED
            runtime.error = f"limit_rejected: status={result.status.value} reason={result.reject_reason}"
            logger.warning("live_executor_limit_rejected: %s", runtime.error)
            return

        # Limit accepted (OPEN / PARTIALLY_FILLED / FILLED immediately).
        # Capture raw venue id before ingest synthesises any per-fill ids.
        if (
            result.exchange_order_id is not None
        ):  # pragma: no branch - production gateways always return id; None branch is defensive
            runtime.exchange_order_id = result.exchange_order_id
        self._ingest_observation(runtime, result, is_maker=True)
        runtime.status = _map_status(result.status, fallback=LegStatus.OPEN)

    # Main loop

    async def _run_leg_loop(
        self,
        runtime: _LegRuntime,
        config: MakerConfig,
        *,
        get_sibling: Callable[[], LegState] | None,
    ) -> None:
        """Per-leg poll loop driven by `decide_next_step` (+ hedge sync)."""
        gateway = self._gateway_for(runtime.spec.exchange)
        while not runtime.is_terminal:
            await asyncio.sleep(self._poll_interval_sec)
            try:
                snapshot = await gateway.fetch_order(
                    symbol=runtime.spec.symbol,
                    client_order_id=runtime.client_order_id,
                )
            except Exception as exc:
                runtime.status = LegStatus.FAILED
                runtime.error = f"poll_transport_error: {type(exc).__name__}: {exc!s}"
                logger.warning("live_executor_poll_failed: %s", runtime.error)
                return
            self._ingest_observation(runtime, snapshot, is_maker=not runtime.in_fallback)
            runtime.status = _map_status(snapshot.status, fallback=runtime.status)
            # Terminal status is handled below - `decide_next_step` returns
            # DONE when status is FILLED/CANCELLED/FAILED, so the dispatch path
            # collapses to a single return.

            decision = self._compose_decision(runtime, config, get_sibling)
            if decision.kind is NextStepKind.DONE:
                return
            if decision.kind is NextStepKind.CANCEL_AND_FALLBACK:
                await self._cancel_and_fallback(runtime, decision, config)
                return
            # WAIT - loop again.

    def _compose_decision(
        self,
        runtime: _LegRuntime,
        config: MakerConfig,
        get_sibling: Callable[[], LegState] | None,
    ) -> NextStepDecision:
        """Combine per-leg `decide_next_step` with cross-leg hedge sync."""
        now = self._clock.now()
        own_state = runtime.to_leg_state(now)
        base = decide_next_step(own_state, config)
        if get_sibling is None:
            return base
        sib_state = get_sibling()
        if runtime.spec.side is Side.LONG:
            long_or, _short_or = hedge_sync_override(own_state, sib_state, config)
            override = long_or
        else:
            _long_or, short_or = hedge_sync_override(sib_state, own_state, config)
            override = short_or
        if override is not None and override.kind is NextStepKind.CANCEL_AND_FALLBACK:
            return override
        return base  # pragma: no cover - sibling-not-terminal path; covered indirectly by single-leg loop

    # Cancel + fallback

    async def _cancel_and_fallback(
        self,
        runtime: _LegRuntime,
        decision: NextStepDecision,
        config: MakerConfig,
    ) -> None:
        gateway = self._gateway_for(runtime.spec.exchange)
        try:
            cancel_snapshot = await gateway.cancel_order(
                symbol=runtime.spec.symbol,
                client_order_id=runtime.client_order_id,
            )
        except Exception as exc:
            runtime.status = LegStatus.FAILED
            runtime.error = f"cancel_transport_error: {type(exc).__name__}: {exc!s}"
            logger.warning("live_executor_cancel_failed: %s", runtime.error)
            return

        # Reconcile any extra fills that landed between our last poll and the
        # cancel response - common when a taker hits at the same instant we
        # cancelled.
        self._ingest_observation(runtime, cancel_snapshot, is_maker=True)

        # The remaining qty after reconciliation may have shrunk to zero - in
        # that case the leg is effectively FILLED, no fallback needed.
        if runtime.remaining_qty() == 0:  # pragma: no cover - cancel-race; rare timing artefact
            runtime.status = LegStatus.FILLED
            return

        if runtime.plan.fallback_strategy != "market":  # pragma: no cover - test-only config
            runtime.status = LegStatus.CANCELLED
            return

        await self._place_market_for_remainder(runtime, reason=decision.reason or "policy_fallback")

    async def _place_market_for_remainder(self, runtime: _LegRuntime, *, reason: str) -> None:
        """Submit a MARKET order for whatever quantity still needs to fill."""
        gateway = self._gateway_for(runtime.spec.exchange)
        remaining = runtime.remaining_qty()
        if remaining <= 0:  # pragma: no cover - defensive; callers guard
            runtime.status = LegStatus.FILLED
            return

        runtime.in_fallback = True
        runtime.fallback_count += 1
        fallback_client_id = _mint_client_order_id()
        runtime.client_order_id = fallback_client_id  # subsequent polls (none expected for MARKET) target this id
        # Reset per-order observation baseline - the MARKET response's
        # `filled_quantity` is absolute for that order, not a continuation of
        # the LIMIT's cumulative.
        runtime.reset_observation_baseline()
        try:
            result = await gateway.place_order(
                OrderRequest(
                    symbol=runtime.spec.symbol,
                    exchange=runtime.spec.exchange,
                    side=runtime.spec.side,
                    quantity=Quantity(remaining),
                    order_type=OrderType.MARKET,
                    client_order_id=fallback_client_id,
                    reduce_only=runtime.spec.reduce_only,
                )
            )
        except Exception as exc:
            runtime.status = LegStatus.FAILED
            runtime.error = f"market_fallback_transport_error ({reason}): {type(exc).__name__}: {exc!s}"
            logger.warning("live_executor_market_fallback_failed: %s", runtime.error)
            return

        if result.status in (OrderStatus.REJECTED, OrderStatus.FAILED):
            runtime.status = LegStatus.FAILED
            runtime.error = f"market_fallback_rejected: status={result.status.value}"
            logger.warning("live_executor_market_fallback_rejected: %s", runtime.error)
            return

        # MARKET responses are aggregate; ingest as a single taker fill. MARKET
        # fallback is the order that actually carries the position state
        # forward - overwrite the LIMIT's id so callers get the right reference
        # for funding/fee reconcile.
        if (
            result.exchange_order_id is not None
        ):  # pragma: no branch - production gateways always return id; None branch is defensive
            runtime.exchange_order_id = result.exchange_order_id
        self._ingest_observation(runtime, result, is_maker=False)
        runtime.status = LegStatus.FILLED if runtime.remaining_qty() == 0 else LegStatus.CANCELLED
        if runtime.status is LegStatus.CANCELLED:  # pragma: no cover - rare partial-market response
            logger.warning(
                "live_executor_market_fallback_partial: filled=%s requested=%s",
                runtime.cumulative_filled_qty,
                runtime.spec.quantity.value,
            )

    # Observation ingestion

    def _ingest_observation(
        self,
        runtime: _LegRuntime,
        observation: OrderResult | OrderSnapshot,
        *,
        is_maker: bool,
    ) -> None:
        """Compute delta from the CURRENT-ORDER baseline and append a FillEvent if anything new filled."""
        new_total_qty = _filled_qty_of(observation)
        if new_total_qty <= runtime._observed_qty_current_order:
            return  # no new fill on the current order

        delta_qty = new_total_qty - runtime._observed_qty_current_order
        new_total_fees = _fees_of(observation).amount
        delta_fees = new_total_fees - runtime._observed_fees_current_order
        price = _fill_price_of(observation)
        ts = _filled_at_of(observation) or self._clock.now()
        exch_oid = _exchange_order_id_of(observation) or "live-no-oid"

        # Synthetic per-observation fill id. Real per-trade ids would require
        # fetch_my_trades (deferred to M9 reconciler).
        slice_no = sum(1 for f in runtime.fills if f.exchange_fill_id.startswith(exch_oid))
        fill_id = f"{exch_oid}-{slice_no}"

        runtime.fills.append(
            FillEvent(
                price=price,
                qty=delta_qty,
                fee_usd=delta_fees,
                fee_currency="USDT",
                is_maker=is_maker,
                exchange_fill_id=fill_id,
                ts=ts,
            )
        )
        runtime._observed_qty_current_order = new_total_qty
        runtime._observed_fees_current_order = new_total_fees

    # Gateway lookup

    def _gateway_for(self, exchange: Exchange) -> ExchangeGateway:
        gw = self._gateways.get(exchange)
        if gw is None:  # pragma: no cover - DI guarantees coverage at startup
            raise KeyError(f"no gateway registered for {exchange.name!r}")
        return gw


# Helpers


def _mint_client_order_id() -> str:
    """Compact UUID4 hex token; profile.sanitize_client_order_id at gateway boundary reshapes per venue
    if needed.
    """
    return uuid.uuid4().hex


def _caps_from_profile(profile: ExchangeProfile) -> MakerCapabilities:
    return MakerCapabilities(
        post_only_supported=profile.post_only_supported(),
        default_offset_bps=profile.default_maker_offset_bps(),
        default_timeout_sec=profile.default_maker_timeout_sec(),
    )


def _quote_from_market_quote(mq: MarketQuote) -> Quote:
    return Quote(bid=mq.bid.value, ask=mq.ask.value, mid=mq.mid.value, ts=mq.timestamp)


def _map_status(order_status: OrderStatus, *, fallback: LegStatus) -> LegStatus:
    """OrderStatus -> LegStatus. `fallback` is the leg's prior status - used when the snapshot's status
    doesn't map cleanly (e.g. NOT_FOUND on a transient poll race).
    """
    if order_status is OrderStatus.FILLED:
        return LegStatus.FILLED
    if order_status is OrderStatus.PARTIALLY_FILLED:
        return LegStatus.PARTIALLY_FILLED
    if order_status is OrderStatus.OPEN:
        return LegStatus.OPEN
    if (
        order_status is OrderStatus.CANCELLED
    ):  # pragma: no cover - fetch_order rarely returns CANCELLED; cancel path uses dedicated handler
        return LegStatus.CANCELLED
    if order_status in (
        OrderStatus.REJECTED,
        OrderStatus.FAILED,
    ):  # pragma: no cover - defensive; handled at placement
        return LegStatus.FAILED
    return fallback  # pragma: no cover - NOT_FOUND on a poll mid-cancel; very rare


def _filled_qty_of(obs: OrderResult | OrderSnapshot) -> Decimal:
    return obs.filled_quantity.value


def _fees_of(obs: OrderResult | OrderSnapshot) -> Money:
    return obs.fees_paid


def _fill_price_of(obs: OrderResult | OrderSnapshot) -> Decimal:
    # No reported fill price -> guard with zero so we don't crash on a
    # malformed gateway response. Caller skips when delta is 0 anyway.
    return obs.fill_price.value if obs.fill_price is not None else Decimal(0)


def _filled_at_of(obs: OrderResult | OrderSnapshot) -> datetime | None:
    return obs.filled_at


def _exchange_order_id_of(obs: OrderResult | OrderSnapshot) -> str | None:
    return obs.exchange_order_id
