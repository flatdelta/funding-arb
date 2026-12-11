from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

import structlog

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.public_trade import PublicTrade
from bot.application.ports.clock import Clock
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
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.profile import ExchangeProfile
from bot.infrastructure.exchanges.profiles import profile_for


logger = logging.getLogger(__name__)
# Dedicated structlog channel for fill-event INFO logs. The legacy `logger`
# above (stdlib) still handles the debug/warning fast-path; adding structlog
# alongside is the least-invasive way to surface fill outcomes in the JSON
# operator stream without touching every existing log line.
_fill_log = structlog.get_logger(__name__)


class QuoteSource(Protocol):
    """Minimal protocol DryRunExecutor needs from a quote provider."""

    async def get_quote(self, symbol: Symbol) -> MarketQuote: ...

    async def get_recent_trades(  # pragma: no cover - protocol stub; impls covered separately
        self,
        symbol: Symbol,
        *,
        since: datetime,
        limit: int = 50,
    ) -> list[PublicTrade]: ...


# Internal runtime


@dataclass
class _LegRuntime:
    """Per-leg state for the virtual-fill loop. Simpler than the live runtime because there's no
    on-the-wire order / no per-order fill aggregate to reconcile - every fill is synthesised
    in-process.
    """

    spec: LegSpec
    plan: ExecutionPlan
    started_at: datetime
    status: LegStatus = LegStatus.PENDING
    fills: list[FillEvent] = field(default_factory=list)
    fallback_count: int = 0
    error: str | None = None
    # Quote captured at plan-placement time. Carried so the fill-event log can
    # show how far the BBO drifted between placement and fill/fallback - the
    # primary diagnostic for tuning offset_bps / timeout_sec.
    initial_quote: Quote | None = None
    # Synthetic id that stands in for an "exchange order id" in dry_run. No
    # live gateway is touched, so this is purely internal - but the use case
    # wires it into Order.exchange_order_id, where it must be distinct from
    # FillEvent.exchange_fill_id to avoid the live-path `-{slice_no}` suffix
    # collision (see LegExecutionResult docstring).
    exchange_order_id: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in (LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.FAILED)

    @property
    def cumulative_filled_qty(self) -> Decimal:
        return sum((f.qty for f in self.fills), start=Decimal(0))

    @property
    def cumulative_fees(self) -> Decimal:
        return sum((f.fee_usd for f in self.fills), start=Decimal(0))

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
        elif self.cumulative_filled_qty > 0:  # pragma: no cover - taker fallback always fills remainder in v1
            outcome = "partially_filled"
        else:  # pragma: no cover - defensive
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


# DryRunExecutor


class DryRunExecutor:
    """Virtual-fill executor for dry_run mode."""

    def __init__(
        self,
        *,
        quote_sources: Mapping[Exchange, QuoteSource],
        clock: Clock,
        poll_interval_sec: float = 1.0,
    ) -> None:
        self._quote_sources = quote_sources
        self._clock = clock
        self._poll_interval_sec = poll_interval_sec

    # ExecutorPort

    async def execute_leg(
        self,
        spec: LegSpec,
        config: MakerConfig,
    ) -> LegExecutionResult:
        runtime = await self._initialise_leg(spec, config)
        if runtime.is_terminal:
            return runtime.to_result()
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
        quote_source = self._quote_source_for(spec.exchange)
        profile = profile_for(spec.exchange)
        caps = _caps_from_profile(profile)

        try:
            mq = await quote_source.get_quote(spec.symbol)
        except Exception as exc:
            runtime = _LegRuntime(
                spec=spec,
                plan=_marker_plan(),
                started_at=self._clock.now(),
                status=LegStatus.FAILED,
                error=f"quote_source_error: {type(exc).__name__}: {exc!s}",
            )
            logger.warning("dry_run_executor_quote_failed: %s", runtime.error)
            return runtime

        quote = _quote_from_market_quote(mq)
        plan = plan_placement(spec, quote, caps, config)

        runtime = _LegRuntime(
            spec=spec,
            plan=plan,
            started_at=self._clock.now(),
            initial_quote=quote,
        )

        # MARKET kill-switch plan -> immediately synthesize taker fill at
        # current mid. No loop needed.
        if plan.order_type == "market":
            self._record_taker_fill(runtime, profile, quote, reason="kill_switch_or_plan")
            return runtime

        runtime.status = LegStatus.OPEN
        return runtime

    # Main loop

    async def _run_leg_loop(
        self,
        runtime: _LegRuntime,
        config: MakerConfig,
        *,
        get_sibling: Callable[[], LegState] | None,
    ) -> None:
        quote_source = self._quote_source_for(runtime.spec.exchange)
        profile = profile_for(runtime.spec.exchange)
        while not runtime.is_terminal:  # pragma: no branch - loop body always returns from within
            await asyncio.sleep(self._poll_interval_sec)
            try:
                mq = await quote_source.get_quote(runtime.spec.symbol)
            except Exception as exc:
                runtime.status = LegStatus.FAILED
                runtime.error = f"quote_source_error: {type(exc).__name__}: {exc!s}"
                logger.warning("dry_run_executor_poll_failed: %s", runtime.error)
                return

            quote = _quote_from_market_quote(mq)
            limit_price = runtime.plan.limit_price.value  # type: ignore[union-attr]  # LIMIT plan has limit_price

            # Maker fill: prefer the trade-flow model (someone aggressed at our
            # level) over BBO-cross. BBO-cross is kept as the secondary signal
            # so a venue whose public trade feed is stale or unavailable still
            # has a fallback path.
            crossed_by_trade = await self._trades_cross_limit(
                quote_source,
                runtime,
                limit_price,
            )
            crossed_by_bbo = _quote_crosses_limit(runtime.spec.side, limit_price, quote)
            if crossed_by_trade or crossed_by_bbo:
                self._record_maker_fill(runtime, profile, limit_price)
                runtime.status = LegStatus.FILLED
                return

            decision = self._compose_decision(runtime, config, get_sibling)
            if (
                decision.kind is NextStepKind.DONE
            ):  # pragma: no cover - cross-check handles terminal-state shortcuts; DONE here would be defensive
                return
            if decision.kind is NextStepKind.CANCEL_AND_FALLBACK:
                if runtime.plan.fallback_strategy != "market":  # pragma: no cover - test-only config
                    runtime.status = LegStatus.CANCELLED
                    return
                self._record_taker_fill(runtime, profile, quote, reason=decision.reason or "policy_fallback")
                return
            # WAIT - continue.

    async def _trades_cross_limit(
        self,
        quote_source: QuoteSource,
        runtime: _LegRuntime,
        limit_price: Decimal,
    ) -> bool:
        """Return True iff a public trade since `runtime.started_at` would have hit our resting limit.
        Strict (pessimistic): requires the trade price to strictly improve over our limit on the
        relevant side, so we never assume queue-front position.
        """
        if not hasattr(quote_source, "get_recent_trades"):
            return False
        try:
            trades = await quote_source.get_recent_trades(
                runtime.spec.symbol,
                since=runtime.started_at,
            )
        except Exception as exc:  # pragma: no cover - per-call transient guard
            logger.debug("dry_run_trade_flow_failed: %s", exc)
            return False
        if not trades:
            return False
        if runtime.spec.side is Side.LONG:
            # LONG buy at L: a sell-aggressor at or below L would fill us. Strict:
            # must trade STRICTLY below L (i.e., consumed our improved bid).
            return any(t.price < limit_price for t in trades)
        # SHORT sell at L: a buy-aggressor at or above L would fill us.
        return any(t.price > limit_price for t in trades)

    def _compose_decision(
        self,
        runtime: _LegRuntime,
        config: MakerConfig,
        get_sibling: Callable[[], LegState] | None,
    ) -> NextStepDecision:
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
        return base  # pragma: no cover - sibling-not-terminal path

    # Synthetic fill construction

    def _record_maker_fill(
        self,
        runtime: _LegRuntime,
        profile: ExchangeProfile,
        limit_price: Decimal,
    ) -> None:
        qty = runtime.spec.quantity.value
        fee = profile.default_maker_fee * limit_price * qty
        now = self._clock.now()
        fill_id = _mint_dry_fill_id()
        # First fill on this leg defines the "order id" stand-in. Subsequent
        # fills (e.g. taker fallback) get their own fill ids but the order id
        # stays anchored to the first one for caller consistency.
        if (
            runtime.exchange_order_id is None
        ):  # pragma: no branch - in v1 a leg only has one fill (full qty fills atomically)
            runtime.exchange_order_id = fill_id
        runtime.fills.append(
            FillEvent(
                price=limit_price,
                qty=qty,
                fee_usd=fee,
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id=fill_id,
                ts=now,
            )
        )
        _emit_fill_event(
            event="dry_run_maker_fill",
            runtime=runtime,
            fill_price=limit_price,
            elapsed_sec=(now - runtime.started_at).total_seconds(),
            reason="quote_crossed_limit",
        )

    def _record_taker_fill(
        self,
        runtime: _LegRuntime,
        profile: ExchangeProfile,
        quote: Quote,
        *,
        reason: str,
    ) -> None:
        qty = runtime.remaining_qty()
        if qty <= 0:  # pragma: no cover - defensive
            runtime.status = LegStatus.FILLED
            return
        price = quote.mid
        fee = profile.default_taker_fee * price * qty
        now = self._clock.now()
        fill_id = _mint_dry_fill_id()
        if (
            runtime.exchange_order_id is None
        ):  # pragma: no branch - in v1 a leg only has one fill (taker fallback or maker, never both)
            runtime.exchange_order_id = fill_id
        runtime.fills.append(
            FillEvent(
                price=price,
                qty=qty,
                fee_usd=fee,
                fee_currency="USDT",
                is_maker=False,
                exchange_fill_id=fill_id,
                ts=now,
            )
        )
        runtime.fallback_count += 1
        runtime.status = LegStatus.FILLED
        logger.debug("dry_run_taker_fallback: reason=%s qty=%s", reason, qty)
        _emit_fill_event(
            event="dry_run_taker_fallback",
            runtime=runtime,
            fill_price=price,
            elapsed_sec=(now - runtime.started_at).total_seconds(),
            reason=reason,
            final_quote=quote,
        )

    # Source lookup

    def _quote_source_for(self, exchange: Exchange) -> QuoteSource:
        qs = self._quote_sources.get(exchange)
        if qs is None:  # pragma: no cover - DI guarantees coverage
            raise KeyError(f"no QuoteSource registered for {exchange.name!r}")
        return qs


# Helpers


def _mint_dry_fill_id() -> str:
    """`dry-` prefix marks this as a synthetic fill - `audit_dry_run` can distinguish virtual fills
    from imported real fills if both ever land in the same table by accident.
    """
    return f"dry-{uuid.uuid4().hex}"


def _caps_from_profile(profile: ExchangeProfile) -> MakerCapabilities:
    return MakerCapabilities(
        post_only_supported=profile.post_only_supported(),
        default_offset_bps=profile.default_maker_offset_bps(),
        default_timeout_sec=profile.default_maker_timeout_sec(),
    )


def _quote_from_market_quote(mq: MarketQuote) -> Quote:
    return Quote(bid=mq.bid.value, ask=mq.ask.value, mid=mq.mid.value, ts=mq.timestamp)


def _quote_crosses_limit(side: Side, limit_price: Decimal, quote: Quote) -> bool:
    """Does the current quote cross our resting limit?"""
    if side is Side.LONG:
        return quote.ask <= limit_price
    return quote.bid >= limit_price


def _emit_fill_event(
    *,
    event: str,
    runtime: _LegRuntime,
    fill_price: Decimal,
    elapsed_sec: float,
    reason: str,
    final_quote: Quote | None = None,
) -> None:
    """Emit one INFO-level structlog event per maker fill / taker fallback."""
    side = runtime.spec.side.value
    plan = runtime.plan
    initial = runtime.initial_quote
    fields: dict[str, object] = {
        "symbol": str(runtime.spec.symbol),
        "exchange": runtime.spec.exchange.name,
        "side": side,
        "qty": str(runtime.spec.quantity.value),
        "plan_limit_price": str(plan.limit_price.value) if plan.limit_price is not None else None,
        "fill_price": str(fill_price),
        "elapsed_sec": round(elapsed_sec, 3),
        "timeout_sec_plan": plan.timeout_sec,
        "reason": reason,
    }
    if initial is not None:  # pragma: no branch - initial always present in observed paths
        fields["initial_bid"] = str(initial.bid)
        fields["initial_ask"] = str(initial.ask)
        # Offset of the limit from the relevant side of the BBO, in bps.
        if plan.limit_price is not None:
            ref = initial.ask if side == "long" else initial.bid
            if ref > 0:  # pragma: no branch - Quote DTO enforces positive prices
                offset = (plan.limit_price.value - ref) / ref * Decimal(10_000)
                fields["offset_bps_actual"] = str(round(offset, 3))
    if final_quote is not None:
        fields["final_bid"] = str(final_quote.bid)
        fields["final_ask"] = str(final_quote.ask)
        # BBO drift from initial to final, on the relevant side.
        if initial is not None:  # pragma: no branch - paired with above
            init_ref = initial.ask if side == "long" else initial.bid
            final_ref = final_quote.ask if side == "long" else final_quote.bid
            if init_ref > 0:  # pragma: no branch - Quote DTO enforces positive prices
                drift_bps = (final_ref - init_ref) / init_ref * Decimal(10_000)
                # Positive drift on LONG = ask rose (worse for us); positive
                # drift on SHORT = bid rose (better for us).
                fields["bbo_drift_bps"] = str(round(drift_bps, 3))
    _fill_log.info(event, **fields)


def _marker_plan() -> ExecutionPlan:
    """Sentinel plan used when quote fetch fails during init - never consulted (runtime is already
    FAILED) but `to_leg_state` needs *something* shaped like an ExecutionPlan if the test inspects
    runtime mid-failure.
    """
    from bot.domain.value_objects.money import Price

    return ExecutionPlan(
        order_type="limit",
        limit_price=Price(Decimal(1)),
        post_only=False,
        timeout_sec=0,
        fallback_strategy="none",
    )
