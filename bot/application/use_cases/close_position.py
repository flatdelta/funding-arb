"""Closes an open position by placing flatten orders on both legs, updating the Position aggregate,
writing a TradeRecord to the journal, and committing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from structlog import get_logger

from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
)
from bot.application.ports.clock import Clock
from bot.application.ports.event_bus import EventBus
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.executor import ExecutorPort, LegExecutionResult
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.ports.notifier import Notifier, Severity
from bot.application.ports.trade_repository import TradeRecord
from bot.application.services.close_failure_tracker import (
    CloseFailureTracker,
    FailureNoticeKind,
)
from bot.application.services.maker_execution_policy import LegSpec, MakerConfig
from bot.application.use_cases.open_position import reconcile_order_fees
from bot.domain.entities.order import Order
from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import FeeSource, LegRole, OrderState
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side


logger = get_logger()


# Result types


class CloseOutcome(StrEnum):
    CLOSED = "closed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Closed:
    position: Position
    trade_record: TradeRecord
    outcome: CloseOutcome = CloseOutcome.CLOSED


@dataclass(frozen=True, slots=True)
class CloseFailure:
    reason: str
    long_result: OrderResult | None
    short_result: OrderResult | None
    outcome: CloseOutcome = CloseOutcome.FAILED


CloseDecision = Closed | CloseFailure


# Request


class Urgency(StrEnum):
    ROUTINE = "routine"
    EMERGENCY = "emergency"


_EMERGENCY_EXIT_REASONS = frozenset({ExitReason.BASIS_DIVERGED, ExitReason.LIQUIDITY_LOST, ExitReason.LIQUIDATED})


def urgency_for(reason: ExitReason) -> Urgency:
    return Urgency.EMERGENCY if reason in _EMERGENCY_EXIT_REASONS else Urgency.ROUTINE


@dataclass(frozen=True, slots=True)
class CloseRequest:
    position_id: PositionId
    reason: ExitReason
    urgency: Urgency = Urgency.ROUTINE
    # ExitDecision.branch - WHICH rule fired. Reasons are shared between rules;
    # branches are not.
    branch: str | None = None
    # The mid each leg was quoted at when the exit decision was made. Persisted
    # on the close orders so the cost of closing is measurable the same way
    # entry cost already is -- against the price the decision was based on,
    # with no extra call to the venue on a distress path.
    long_reference_price: Price | None = None
    short_reference_price: Price | None = None


# Use case


class ClosePositionUseCase:
    def __init__(
        self,
        *,
        uow_factory: Callable[..., Any],
        gateways: dict,
        event_bus: EventBus,
        notifier: Notifier,
        clock: Clock,
        fee_provider: FeeProvider,
        executor: ExecutorPort | None = None,
        maker_config: MakerConfig | None = None,
        maker_halt_switch: HaltSwitch | None = None,
        failure_tracker: CloseFailureTracker | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._gateways = gateways
        self._event_bus = event_bus
        self._notifier = notifier
        self._clock = clock
        self._fee_provider = fee_provider
        # Close-stuck escalation. Optional so tests and legacy call sites keep
        # working; default knobs apply when the DI container doesn't inject a
        # configured tracker.
        self._failure_tracker = failure_tracker or CloseFailureTracker(clock=clock)
        self._executor = executor
        self._maker_config = maker_config
        self._maker_halt_switch = maker_halt_switch

    async def execute(self, request: CloseRequest) -> CloseDecision:
        # Load inside the UoW so we know we're closing on fresh state.
        async with self._uow_factory() as uow:
            position = await uow.positions.get(request.position_id)
            if position is None:
                self._failure_tracker.forget(request.position_id)
                return CloseFailure(
                    reason=f"position {request.position_id} not found",
                    long_result=None,
                    short_result=None,
                )
            if not position.is_open:
                # Closed by other means (e.g. operator SQL) - the retry loop is
                # over, drop any stuck-close tracking silently.
                self._failure_tracker.forget(request.position_id)
                return CloseFailure(
                    reason=f"position is {position.state.value}, not open",
                    long_result=None,
                    short_result=None,
                )

            pair = position.pair
            long_gw = self._gateways.get(pair.long_exchange)
            short_gw = self._gateways.get(pair.short_exchange)
            if long_gw is None or short_gw is None:  # pragma: no cover - missing-gateway close guard
                return CloseFailure(
                    reason="missing gateway for close",
                    long_result=None,
                    short_result=None,
                )

            long_leg = position.long_leg
            short_leg = position.short_leg
            if long_leg is None or short_leg is None:  # pragma: no cover - half-open guard at close
                raise RuntimeError("Position legs missing during close")

            # Per-leg retry idempotency: fills from a prior partial close
            # attempt are authoritative - that leg is already flat on the
            # exchange and must not be re-sent (see module docstring).
            prior_close_fills = await self._prior_filled_close_orders(uow, request.position_id)

            unwind_qty = long_leg.quantity.__class__(long_leg.quantity.abs)
            unwind_long_req = OrderRequest(
                symbol=position.symbol,
                exchange=pair.long_exchange,
                side=Side.SHORT,  # opposite side to flatten
                quantity=unwind_qty,
                order_type=OrderType.MARKET,
                reduce_only=True,
            )
            unwind_short_req = OrderRequest(
                symbol=position.symbol,
                exchange=pair.short_exchange,
                side=Side.LONG,  # opposite side to flatten
                quantity=unwind_qty,
                order_type=OrderType.MARKET,
                reduce_only=True,
            )

        # Routine exits go through the maker-first executor; emergency exits
        # (pre-liq / kill-switch / margin-emergency) always bypass to direct
        # MARKET - hedge integrity wins over maker capture when the position is
        # in distress. A partial-close retry also bypasses: one leg is already
        # flat, so the position is naked and the remaining leg must close now
        # (taker), not sit on a maker quote - and execute_paired has no
        # single-leg mode anyway.
        if (
            request.urgency is Urgency.ROUTINE
            and not prior_close_fills
            and self._executor is not None
            and self._maker_config is not None
            and self._maker_config.enabled
            and not await self._maker_executor_halted()
        ):
            return await self._close_via_executor(
                request=request,
                position=position,
                unwind_qty=unwind_qty,
            )

        # Place close orders outside the load-UoW
        # Each close leg: PENDING -> place -> terminal, in two more UoWs. Legs
        # already flattened by a prior attempt reuse their recorded fill
        # instead of being re-sent.
        long_res: OrderResult | None
        short_res: OrderResult | None
        reused_long = prior_close_fills.get(LegRole.CLOSE_LONG)
        if reused_long is not None:
            long_close_order = reused_long
            long_res = _result_from_reused_close(reused_long, unwind_long_req)
            self._log_reused_leg(position, reused_long)
        else:
            long_close_order, long_res = await self._place_close_leg(
                position=position,
                leg_role=LegRole.CLOSE_LONG,
                gateway=long_gw,
                request=unwind_long_req,
                side=Side.SHORT,
                reference_price=request.long_reference_price,
            )
        reused_short = prior_close_fills.get(LegRole.CLOSE_SHORT)
        if reused_short is not None:
            short_close_order = reused_short
            short_res = _result_from_reused_close(reused_short, unwind_short_req)
            self._log_reused_leg(position, reused_short)
        else:
            short_close_order, short_res = await self._place_close_leg(
                position=position,
                leg_role=LegRole.CLOSE_SHORT,
                gateway=short_gw,
                request=unwind_short_req,
                side=Side.LONG,
                reference_price=request.short_reference_price,
            )

        # Did both legs fill deterministically? Inline the null-checks so mypy
        # can narrow long_res / short_res to OrderResult at the _finalize_close
        # call below.
        if long_res is None or short_res is None or not long_res.is_filled or not short_res.is_filled:
            await self._notify_close_failed(
                position,
                long_status=_status(long_res),
                short_status=_status(short_res),
            )
            return CloseFailure(
                reason="one or both legs failed to unwind",
                long_result=long_res,
                short_result=short_res,
            )

        # Both filled - reconcile per-order fees from the exchange before
        # finalizing. Mirrors the open path (open_position.py:499-500): by the
        # time we get here both legs are flat, so the extra ~300ms /userTrades
        # roundtrip is acceptable.
        await reconcile_order_fees(
            order=long_close_order,
            gateway=long_gw,
            fee_provider=self._fee_provider,
            clock=self._clock,
            persist_order=self._persist_order,
        )
        await reconcile_order_fees(
            order=short_close_order,
            gateway=short_gw,
            fee_provider=self._fee_provider,
            clock=self._clock,
            persist_order=self._persist_order,
        )

        return await self._finalize_close(
            position_id=request.position_id,
            reason=request.reason,
            branch=request.branch,
            long_res=long_res,
            short_res=short_res,
            long_close_order=long_close_order,
            short_close_order=short_close_order,
        )

    # helpers

    async def _notify_close_failed(
        self,
        position: Position,
        *,
        long_status: str,
        short_status: str,
        via: str = "",
    ) -> None:
        """Report one failed close attempt, escalating when it looks stuck."""
        notice = self._failure_tracker.record_failure(position.id)
        legs = f"long={long_status}, short={short_status}"
        via_tag = f" ({via})" if via else ""
        logger.warning(
            "close_failed",
            position_id=position.id.value,
            symbol=str(position.symbol),
            long_status=long_status,
            short_status=short_status,
            attempts=notice.attempts,
            notice=notice.kind.value,
        )
        if notice.kind is FailureNoticeKind.SILENT:
            return
        if notice.kind is FailureNoticeKind.ATTEMPT:
            message = (
                f"close{via_tag} failed for {position.symbol} (pos {position.id}): {legs} "
                f"(attempt {notice.attempts}/{self._failure_tracker.alert_after_attempts})"
            )
        else:
            hours_stuck = (self._clock.now() - notice.first_failure_at).total_seconds() / 3600
            reminder_tag = " (reminder)" if notice.kind is FailureNoticeKind.REMIND else ""
            message = (
                f"\N{POLICE CARS REVOLVING LIGHT} CLOSE STUCK{reminder_tag}: {position.symbol} "
                f"(pos {position.id}) failed {notice.attempts} close attempts over {hours_stuck:.1f}h "
                f"({legs}{via_tag}). Manual intervention required - the bot keeps retrying, "
                f"next reminder in {self._failure_tracker.remind_hours:g}h."
            )
            logger.error(
                "close_stuck",
                position_id=position.id.value,
                symbol=str(position.symbol),
                attempts=notice.attempts,
                hours_stuck=round(hours_stuck, 1),
                reminder=notice.kind is FailureNoticeKind.REMIND,
            )
        await self._notifier.send(severity=Severity.ERROR, message=message)

    @staticmethod
    async def _prior_filled_close_orders(uow: Any, position_id: PositionId) -> dict[LegRole, Order]:
        """Earliest FILLED close order per leg role, from prior attempts."""
        prior: dict[LegRole, Order] = {}
        orders = await uow.orders.list_by_position(position_id)
        for order in sorted(orders, key=lambda o: o.created_at):
            if order.leg_role not in (LegRole.CLOSE_LONG, LegRole.CLOSE_SHORT):
                continue
            if order.state is not OrderState.FILLED:
                continue
            if order.fill_price is None or order.filled_quantity is None:  # pragma: no cover - corrupt-fill guard
                continue
            prior.setdefault(order.leg_role, order)
        return prior

    @staticmethod
    def _log_reused_leg(position: Position, order: Order) -> None:
        logger.info(
            "close_leg_reused",
            position_id=position.id.value,
            symbol=str(position.symbol),
            leg_role=order.leg_role.value,
            order_id=order.id.value,
            fill_price=str(order.fill_price.value) if order.fill_price is not None else None,
            filled_at=order.filled_at.isoformat() if order.filled_at is not None else None,
        )

    async def _place_close_leg(
        self,
        *,
        position: Position,
        leg_role: LegRole,
        gateway: ExchangeGateway,
        request: OrderRequest,
        side: Side,
        reference_price: Price | None = None,
    ) -> tuple[Order, OrderResult | None]:
        """Place a single close-side order, persisting the Order record through its PENDING -> terminal
        lifecycle. Returns the Order and the deterministic OrderResult (or None on transport error).
        """
        order = Order.new_pending(
            leg_role=leg_role,
            exchange=request.exchange,
            symbol=request.symbol,
            side=side,
            order_type="market",
            quantity=request.quantity,
            limit_price=None,
            position_id=position.id,
            created_at=self._clock.now(),
            reference_price=reference_price,
        )
        await self._persist_order(order)
        logger.info(
            "order_pending",
            order_id=order.id.value,
            client_order_id=order.client_order_id,
            position_id=position.id.value,
            leg_role=order.leg_role.value,
            exchange=str(order.exchange),
            symbol=str(order.symbol),
        )

        # Attach the entity's client_order_id to the gateway request so the
        # exchange echoes it and fetch_order/cancel_order can locate the order
        # later by our id.
        request_with_id = replace(request, client_order_id=order.client_order_id)

        try:
            result = await gateway.place_order(request_with_id)
        except Exception as exc:
            logger.error(
                "order_transport_error",
                order_id=order.id.value,
                leg_role=order.leg_role.value,
                symbol=str(position.symbol),
                exc_type=type(exc).__name__,
                error=repr(exc)[:500],
            )
            order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=self._clock.now(),
            )
            await self._persist_order(order)
            return order, None

        # Deterministic response - transition entity accordingly.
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
        else:
            order.mark_rejected(
                error_code=result.status.value,
                error_message=f"gateway returned status={result.status.value}",
                occurred_at=now,
            )
            logger.warning(
                "order_rejected",
                order_id=order.id.value,
                status=result.status.value,
            )
        await self._persist_order(order)
        return order, result

    async def _finalize_close(
        self,
        *,
        position_id: PositionId,
        reason: ExitReason,
        branch: str | None = None,
        long_res: OrderResult,
        short_res: OrderResult,
        long_close_order: Order,
        short_close_order: Order,
    ) -> CloseDecision:
        """Both legs filled - transition Position to CLOSED, append TradeRecord."""
        if long_res.fill_price is None or short_res.fill_price is None:  # pragma: no cover - invariant guard
            raise RuntimeError(
                f"exit legs FILLED but fill_price is None: long={long_res.fill_price}, short={short_res.fill_price}"
            )

        async with self._uow_factory() as uow:
            position = await uow.positions.get(position_id)
            if position is None:  # pragma: no cover - position-vanished race; live-only
                self._failure_tracker.forget(position_id)
                return CloseFailure(
                    reason=f"position {position_id} disappeared between close-tick and finalize",
                    long_result=long_res,
                    short_result=short_res,
                )
            pair = position.pair
            long_leg = position.long_leg
            short_leg = position.short_leg
            if long_leg is None or short_leg is None:  # pragma: no cover - half-open guard at finalize
                raise RuntimeError("Position legs missing at finalize")

            now = self._clock.now()
            # Mirror open_position.py:716 - exit fees come from per-order
            # reconciled values. After reconcile_order_fees(), each close order
            # carries EXCHANGE-authoritative fees (or a DEFAULT estimate if
            # /userTrades was unreachable).
            exit_fees = long_close_order.fees_paid + short_close_order.fees_paid
            if exit_fees.amount != 0:  # pragma: no cover - exit-fees record branch
                position.record_fees(amount=exit_fees, occurred_at=now)
                # The close orders are persisted further down, so the fee
                # column cannot be recomputed from them yet - add the known
                # amount in place instead. The reconcile loop later corrects
                # the total against the orders themselves.
                await uow.positions.add_fees(position.id, exit_fees)

            # Take funding from the ledger rather than from this object.
            position._funding_received = await uow.positions.refresh_funding_from_ledger(position.id)

            position.close(
                long_exit_price=long_res.fill_price,
                short_exit_price=short_res.fill_price,
                reason=reason,
                occurred_at=now,
                branch=branch,
            )

            trade = TradeRecord(
                position_id=position.id,
                symbol=position.symbol,
                long_exchange=pair.long_exchange,
                short_exchange=pair.short_exchange,
                opened_at=position.opened_at,
                closed_at=position.closed_at,
                long_entry_price=long_leg.price,
                long_exit_price=long_res.fill_price,
                short_entry_price=short_leg.price,
                short_exit_price=short_res.fill_price,
                quantity=Quantity(long_leg.quantity.abs),
                funding_received=position.funding_received,
                realized_pnl=position.realized_pnl(),
                total_fees=position.fees_paid,
                close_reason=position.close_reason,
                close_branch=position.close_branch,
            )

            await uow.positions.save(position)
            await uow.trades.append(trade)
            await uow.commit()

        logger.info(
            "position_closed",
            position_id=position.id.value,
            symbol=str(position.symbol),
            realized_pnl=str(position.realized_pnl().amount),
            reason=reason.value,
        )

        # Close-stuck bookkeeping: clear the failure counter, and if this
        # position had already escalated, tell the operator it recovered.
        recovered_after = self._failure_tracker.record_success(position.id)
        if recovered_after is not None:
            await self._notifier.send(
                severity=Severity.INFO,
                message=(
                    f"close recovered: {position.symbol} (pos {position.id}) "
                    f"closed after {recovered_after} failed attempts"
                ),
            )

        # Dispatch events after commit.
        events = position.pull_events()
        if events:  # pragma: no cover - non-empty-events publish branch
            await self._event_bus.publish(events)

        return Closed(position=position, trade_record=trade)

    async def _persist_order(self, order: Order) -> None:
        """Save an order record in its own UoW (one-commit wrapper)."""
        async with self._uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

    async def _maker_executor_halted(self) -> bool:
        if self._maker_halt_switch is None:
            return False
        return await self._maker_halt_switch.is_halted()

    async def _close_via_executor(
        self,
        *,
        request: CloseRequest,
        position: Position,
        unwind_qty: Quantity,
    ) -> CloseDecision:
        assert self._executor is not None
        assert self._maker_config is not None

        pair = position.pair
        # Build CLOSE orders for paper trail. order_type=limit since the
        # executor will plan maker-first; if it falls back to MARKET the
        # entity's filled_quantity / fill_price still update correctly.
        long_close_order = Order.new_pending(
            leg_role=LegRole.CLOSE_LONG,
            exchange=pair.long_exchange,
            symbol=position.symbol,
            side=Side.SHORT,
            order_type="limit",
            quantity=unwind_qty,
            limit_price=None,
            position_id=position.id,
            created_at=self._clock.now(),
            reference_price=request.long_reference_price,
        )
        short_close_order = Order.new_pending(
            leg_role=LegRole.CLOSE_SHORT,
            exchange=pair.short_exchange,
            symbol=position.symbol,
            side=Side.LONG,
            order_type="limit",
            quantity=unwind_qty,
            limit_price=None,
            position_id=position.id,
            created_at=self._clock.now(),
            reference_price=request.short_reference_price,
        )
        await self._persist_order(long_close_order)
        await self._persist_order(short_close_order)

        # NOTE: spec.side semantics here describe the UNWIND direction: unwind
        # LONG leg = sell on long exchange (Side.SHORT); unwind SHORT leg = buy
        # on short exchange (Side.LONG).
        unwind_long_spec = LegSpec(
            side=Side.SHORT,
            symbol=position.symbol,
            exchange=pair.long_exchange,
            quantity=unwind_qty,
            reduce_only=True,
        )
        unwind_short_spec = LegSpec(
            side=Side.LONG,
            symbol=position.symbol,
            exchange=pair.short_exchange,
            quantity=unwind_qty,
            reduce_only=True,
        )

        try:
            long_res, short_res = await self._executor.execute_paired(
                unwind_long_spec, unwind_short_spec, self._maker_config
            )
        except Exception as exc:
            logger.error(
                "close_executor_paired_error",
                position_id=position.id.value,
                exc_type=type(exc).__name__,
            )
            now = self._clock.now()
            long_close_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=now,
            )
            short_close_order.mark_unknown(
                error_code=type(exc).__name__,
                error_message=repr(exc)[:1000],
                occurred_at=now,
            )
            await self._persist_order(long_close_order)
            await self._persist_order(short_close_order)
            await self._notify_close_failed(
                position,
                long_status="transport_error",
                short_status="transport_error",
                via="executor",
            )
            return CloseFailure(
                reason=f"executor transport error ({type(exc).__name__})",
                long_result=None,
                short_result=None,
            )

        await self._persist_executor_fills(long_close_order, long_res)
        await self._persist_executor_fills(short_close_order, short_res)

        await self._apply_executor_close_result(long_close_order, long_res)
        await self._apply_executor_close_result(short_close_order, short_res)

        long_or = _close_or_from_leg_result(long_res, pair.long_exchange, position.symbol)
        short_or = _close_or_from_leg_result(short_res, pair.short_exchange, position.symbol)

        if not (long_res.outcome == "filled" and short_res.outcome == "filled"):
            await self._notify_close_failed(
                position,
                long_status=long_res.outcome,
                short_status=short_res.outcome,
                via="executor",
            )
            return CloseFailure(
                reason=(
                    f"one or both legs failed to unwind via executor "
                    f"(long={long_res.outcome}, short={short_res.outcome})"
                ),
                long_result=long_or,
                short_result=short_or,
            )

        # `_close_or_from_leg_result` returns OrderResult | None; we've already
        # narrowed to outcome=="filled" on both legs, so they're guaranteed
        # non-None here. Assert to satisfy the type narrower.
        assert long_or is not None
        assert short_or is not None
        return await self._finalize_close(
            position_id=request.position_id,
            reason=request.reason,
            branch=request.branch,
            long_res=long_or,
            short_res=short_or,
            long_close_order=long_close_order,
            short_close_order=short_close_order,
        )

    async def _apply_executor_close_result(
        self,
        order: Order,
        result: LegExecutionResult,
    ) -> None:
        now = self._clock.now()
        if result.outcome == "filled" and result.fills and result.total_filled_qty > 0:
            weighted = sum(f.price * f.qty for f in result.fills) / result.total_filled_qty
            # See open_position._apply_executor_result for why the raw venue id
            # (not the per-fill synthetic) must be used here.
            exch_oid = result.exchange_order_id or result.fills[0].exchange_fill_id
            order.mark_submitted(
                exchange_order_id=exch_oid,
                occurred_at=now,
            )
            order.mark_filled(
                exchange_order_id=exch_oid,
                fill_price=Price(weighted),
                filled_quantity=Quantity(result.total_filled_qty),
                fees_paid=Money(result.total_fees_usd),
                occurred_at=now,
                # See open_position._apply_executor_result - INLINE because the
                # fees are sourced from the executor's per-fill events, not
                # from a post-hoc reconcile.
                fees_source=FeeSource.INLINE,
            )
        else:
            err = (result.error or "").lower()
            if "transport_error" in err:  # pragma: no cover - close transport-error path; covered indirectly
                order.mark_unknown(
                    error_code="executor_transport",
                    error_message=err[:1000],
                    occurred_at=now,
                )
            else:
                order.mark_rejected(
                    error_code="executor_failed",
                    error_message=err[:1000] or f"outcome={result.outcome}",
                    occurred_at=now,
                )
        await self._persist_order(order)

    async def _persist_executor_fills(
        self,
        order: Order,
        result: LegExecutionResult,
    ) -> None:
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


# helpers


def _status(res: OrderResult | None) -> str:
    if res is None:
        return "transport_error"
    return res.status.value


def _result_from_reused_close(order: Order, request: OrderRequest) -> OrderResult:
    """Rebuild the OrderResult of a prior attempt's FILLED close leg so the normal fill-check +
    `_finalize_close` flow can consume it unchanged. Callers only pass orders pre-filtered by
    `_prior_filled_close_orders`, so fill data is guaranteed present.
    """
    if order.fill_price is None or order.filled_quantity is None:  # pragma: no cover - invariant guard
        raise RuntimeError(f"reused close order {order.id} is FILLED but has no fill data")
    return OrderResult(
        request=request,
        status=OrderStatus.FILLED,
        fill_price=order.fill_price,
        filled_quantity=order.filled_quantity,
        fees_paid=order.fees_paid,
        exchange_order_id=order.exchange_order_id,
        filled_at=order.filled_at,
    )


def _close_or_from_leg_result(
    leg_res: LegExecutionResult,
    exchange: Any,  # Exchange - kept as Any to avoid forward-ref complexity
    symbol: Any,  # Symbol
) -> OrderResult | None:
    """Synthesise an OrderResult from a LegExecutionResult so the existing `_finalize_close` (which
    expects OrderResult) can be reused. Returns None on failed outcomes - matches the legacy
    `_place_close_leg` return shape for transport errors.
    """
    if leg_res.outcome != "filled" or not leg_res.fills or leg_res.total_filled_qty <= 0:
        return None
    weighted = sum(f.price * f.qty for f in leg_res.fills) / leg_res.total_filled_qty
    return OrderResult(
        request=OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=leg_res.leg.side,
            quantity=leg_res.leg.quantity,
            order_type=OrderType.LIMIT,
            limit_price=Price(weighted),
            reduce_only=True,
        ),
        status=OrderStatus.FILLED,
        fill_price=Price(weighted),
        filled_quantity=Quantity(leg_res.total_filled_qty),
        fees_paid=Money(leg_res.total_fees_usd),
        exchange_order_id=leg_res.exchange_order_id or leg_res.fills[0].exchange_fill_id,
        filled_at=leg_res.fills[-1].ts,
    )
