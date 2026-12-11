"""Every few minutes, walk the DB for UNKNOWN Orders and ask the exchange what actually happened.
Transition each Order entity according to the exchange's authoritative answer.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

from structlog import get_logger

from bot.application.dto.order import OrderSnapshot, OrderStatus, OrderType
from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.notifier import Notifier, Severity
from bot.domain.entities.order import Order
from bot.domain.entities.order_types import TERMINAL_ORDER_STATES, LegRole, OrderState
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


# Reports


@dataclass(frozen=True, slots=True)
class ResolvedOrder:
    """An Order that successfully transitioned this tick."""

    order_id: str
    client_order_id: str
    exchange: Exchange
    from_state: OrderState
    to_state: OrderState


@dataclass(frozen=True, slots=True)
class UnresolvedOrder:
    """An Order that stayed UNKNOWN this tick (with why)."""

    order_id: str
    client_order_id: str
    exchange: Exchange
    reason: str  # "still open on exchange" / "fetch_order failed" / etc.


@dataclass(frozen=True, slots=True)
class FlaggedPosition:
    """A UNKNOWN Position that needs manual attention."""

    position_id: PositionId
    symbol: str
    reason: str  # human-readable explanation


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    resolved: list[ResolvedOrder] = field(default_factory=list)
    unresolved: list[UnresolvedOrder] = field(default_factory=list)
    positions_resolved_to_failed: list[PositionId] = field(default_factory=list)
    positions_flagged_for_review: list[FlaggedPosition] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return (
            not self.resolved
            and not self.unresolved
            and not self.positions_resolved_to_failed
            and not self.positions_flagged_for_review
        )


@dataclass(frozen=True, slots=True)
class ReconcileRequest:
    grace_period: timedelta = timedelta(seconds=30)
    not_found_grace_period: timedelta = timedelta(minutes=5)
    limit_not_found_grace_period: timedelta = timedelta(minutes=30)
    stale_limit_threshold: timedelta = timedelta(minutes=10)


# Use case


class ReconcileOrdersUseCase:
    def __init__(
        self,
        *,
        uow_factory: Callable[..., Any],
        gateways: Mapping[Exchange, ExchangeGateway],
        notifier: Notifier,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._gateways = gateways
        self._notifier = notifier
        self._clock = clock

    async def execute(
        self,
        request: ReconcileRequest | None = None,
    ) -> ReconcileReport:
        req = request or ReconcileRequest()
        now = self._clock.now()
        grace_cutoff = now - req.grace_period
        not_found_cutoff = now - req.not_found_grace_period
        limit_not_found_cutoff = now - req.limit_not_found_grace_period
        stale_limit_cutoff = now - req.stale_limit_threshold

        # 1. Load UNKNOWN orders (read-only UoW)
        async with self._uow_factory() as uow:
            unknown_orders = list(await uow.orders.list_unknown())

        report = ReconcileReport()

        # 2. Resolve each order that's past grace
        resolved_orders: list[Order] = []
        for order in unknown_orders:
            if order.created_at > grace_cutoff:
                # In grace window - wait for next tick
                continue

            gateway = self._gateways.get(order.exchange)
            if gateway is None:
                report.unresolved.append(
                    UnresolvedOrder(
                        order_id=order.id.value,
                        client_order_id=order.client_order_id,
                        exchange=order.exchange,
                        reason=f"no gateway configured for {order.exchange.name}",
                    )
                )
                continue

            try:
                snapshot = await gateway.fetch_order(
                    symbol=order.symbol,
                    client_order_id=order.client_order_id,
                )
            except Exception as exc:
                logger.warning(
                    "fetch_order_failed",
                    order_id=order.id.value,
                    client_order_id=order.client_order_id,
                    exchange=order.exchange.name,
                    exc_type=type(exc).__name__,
                    error=repr(exc)[:300],
                )
                report.unresolved.append(
                    UnresolvedOrder(
                        order_id=order.id.value,
                        client_order_id=order.client_order_id,
                        exchange=order.exchange,
                        reason=f"fetch_order error: {type(exc).__name__}",
                    )
                )
                continue

            resolution = self._apply_snapshot(
                order=order,
                snapshot=snapshot,
                now=now,
                not_found_cutoff=not_found_cutoff,
                limit_not_found_cutoff=limit_not_found_cutoff,
            )
            if resolution.resolved:
                resolved_orders.append(order)
                report.resolved.append(
                    ResolvedOrder(
                        order_id=order.id.value,
                        client_order_id=order.client_order_id,
                        exchange=order.exchange,
                        from_state=OrderState.UNKNOWN,
                        to_state=order.state,
                    )
                )
            else:
                report.unresolved.append(
                    UnresolvedOrder(
                        order_id=order.id.value,
                        client_order_id=order.client_order_id,
                        exchange=order.exchange,
                        reason=resolution.reason,
                    )
                )

        # 3. Persist resolved orders in individual UoWs
        for order in resolved_orders:
            async with self._uow_factory() as uow:
                await uow.orders.save(order)
                await uow.commit()
            logger.info(
                "order_reconciled",
                order_id=order.id.value,
                client_order_id=order.client_order_id,
                to_state=order.state.value,
            )

        # Resting LIMITs left past `stale_limit_threshold` get a cancel
        # attempt. Common scenario: bot crashed with a maker order on the book;
        # on restart, sweep cancels them before they fill unattended.
        await self._cleanup_stale_limits(report=report, stale_cutoff=stale_limit_cutoff, now=now)

        # Compares `orders.filled_quantity` against `SUM(order_fills.qty)` for
        # each PARTIAL order. Auto-repair if per-fill is ahead; operator alert
        # if aggregate is ahead.
        await self._verify_partial_fills(report=report, now=now)

        # 6. Scan UNKNOWN Positions for resolvable / flaggable cases
        await self._resolve_and_flag_positions(report=report, now=now, exposure_cutoff=not_found_cutoff)

        # 7. Emit operator-facing Telegram summary if anything happened
        await self._notify_summary(report)

        return report

    # Internal

    def _apply_snapshot(
        self,
        *,
        order: Order,
        snapshot: OrderSnapshot,
        now: Any,
        not_found_cutoff: Any,
        limit_not_found_cutoff: Any,
    ) -> _ApplyResult:
        """Map exchange snapshot to Order transition. Returns indicator of whether the order was
        resolved (and should be persisted) plus a reason for unresolved cases.
        """
        status = snapshot.status

        if status is OrderStatus.FILLED:
            if snapshot.fill_price is None:  # pragma: no cover - invariant guard
                return _ApplyResult(False, reason="FILLED snapshot missing fill_price")
            order.mark_filled(
                exchange_order_id=snapshot.exchange_order_id or "",
                fill_price=snapshot.fill_price,
                filled_quantity=snapshot.filled_quantity,
                fees_paid=snapshot.fees_paid,
                occurred_at=snapshot.filled_at or now,
            )
            return _ApplyResult(True)

        if status is OrderStatus.REJECTED:
            order.mark_rejected(
                error_code="exchange_rejected",
                error_message=snapshot.reason,
                occurred_at=now,
            )
            return _ApplyResult(True)

        if status is OrderStatus.CANCELLED:
            order.mark_cancelled(occurred_at=now)
            return _ApplyResult(True)

        if status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
            return _ApplyResult(False, reason=f"still on exchange (status={status.value})")

        if status is OrderStatus.NOT_FOUND:
            effective_cutoff = limit_not_found_cutoff if order.order_type == OrderType.LIMIT else not_found_cutoff
            if order.created_at < effective_cutoff:
                order.mark_failed(
                    error_code="not_found_on_exchange",
                    error_message="exchange returned NOT_FOUND past grace period",
                    occurred_at=now,
                )
                return _ApplyResult(True)
            return _ApplyResult(
                False,
                reason=f"NOT_FOUND, but order too recent (< {effective_cutoff.isoformat()})",
            )

        return _ApplyResult(
            False, reason=f"unhandled status {status.value}"
        )  # pragma: no cover - exhaustive-status fallback

    async def _cleanup_stale_limits(
        self,
        *,
        report: ReconcileReport,
        stale_cutoff: Any,
        now: Any,
    ) -> None:
        """Cancel LIMIT orders left in SUBMITTED/PENDING past the stale threshold. Handles the
        crash-recovery scenario where the executor died holding a resting maker order.
        """
        async with self._uow_factory() as uow:
            stale = list(await uow.orders.list_pending_or_submitted_older_than(cutoff=stale_cutoff))

        for order in stale:
            if order.order_type != OrderType.LIMIT:
                # Stale MARKET orders are a different problem - they should be
                # resolved via fetch_order on the regular UNKNOWN path. Skip
                # here to avoid double-handling.
                continue

            gateway = self._gateways.get(order.exchange)
            if gateway is None:  # pragma: no cover - same DI invariant as step 2
                continue

            try:
                snapshot = await gateway.cancel_order(
                    symbol=order.symbol,
                    client_order_id=order.client_order_id,
                )
            except Exception as exc:
                logger.warning(
                    "stale_limit_cancel_failed",
                    order_id=order.id.value,
                    client_order_id=order.client_order_id,
                    exchange=order.exchange.name,
                    exc_type=type(exc).__name__,
                    error=repr(exc)[:300],
                )
                continue

            transitioned = self._apply_cancel_snapshot(order=order, snapshot=snapshot, now=now)
            if not transitioned:
                continue

            async with self._uow_factory() as uow:
                await uow.orders.save(order)
                await uow.commit()
            report.resolved.append(
                ResolvedOrder(
                    order_id=order.id.value,
                    client_order_id=order.client_order_id,
                    exchange=order.exchange,
                    from_state=OrderState.SUBMITTED,
                    to_state=order.state,
                )
            )
            logger.info(
                "stale_limit_resolved",
                order_id=order.id.value,
                to_state=order.state.value,
            )

    def _apply_cancel_snapshot(
        self,
        *,
        order: Order,
        snapshot: OrderSnapshot,
        now: Any,
    ) -> bool:
        """Map a `cancel_order` response to an Order transition."""
        status = snapshot.status
        if status is OrderStatus.FILLED:
            if snapshot.fill_price is None:  # pragma: no cover - invariant guard
                return False
            order.mark_filled(
                exchange_order_id=snapshot.exchange_order_id or "",
                fill_price=snapshot.fill_price,
                filled_quantity=snapshot.filled_quantity,
                fees_paid=snapshot.fees_paid,
                occurred_at=snapshot.filled_at or now,
            )
            return True
        if status in (OrderStatus.CANCELLED, OrderStatus.NOT_FOUND):
            # NOT_FOUND on cancel = venue forgot it; from our POV there's no
            # resting order to leak, treat as cancelled.
            order.mark_cancelled(occurred_at=now)
            return True
        # OPEN / PARTIALLY_FILLED -> cancel hasn't landed; revisit next sweep.
        return False

    async def _verify_partial_fills(
        self,
        *,
        report: ReconcileReport,
        now: Any,
    ) -> None:
        """Compare aggregate `Order.filled_quantity` against per-fill sum from `order_fills`.
        Reconciles drift in the authoritative direction (per-fill wins) and alerts when aggregate is
        ahead.
        """
        async with self._uow_factory() as uow:
            order_fills = getattr(uow, "order_fills", None)
            if order_fills is None:  # pragma: no cover - back-compat for legacy UoW
                return
            partial_orders = list(await uow.orders.list_by_state(OrderState.PARTIAL))

        for order in partial_orders:
            async with self._uow_factory() as uow:
                fills_sum = await uow.order_fills.total_filled_quantity(order.id)

            current = order.filled_quantity.value if order.filled_quantity is not None else Decimal(0)

            if fills_sum == current:
                continue

            if fills_sum > current:
                # Per-fill is authoritative - repair the aggregate.
                applied = order.apply_reconciled_filled_quantity(
                    filled_quantity=Quantity(fills_sum),
                    occurred_at=now,
                )
                if applied:  # pragma: no branch - pre-check `fills_sum > current` guarantees True
                    async with self._uow_factory() as uow:
                        await uow.orders.save(order)
                        await uow.commit()
                    logger.info(
                        "partial_fill_aggregate_repaired",
                        order_id=order.id.value,
                        from_qty=str(current),
                        to_qty=str(fills_sum),
                    )
                continue

            # fills_sum < current - aggregate is ahead of per-fill. We don't
            # fabricate fills; flag for operator review.
            logger.warning(
                "partial_fill_aggregate_ahead_of_per_fill",
                order_id=order.id.value,
                aggregate_qty=str(current),
                per_fill_sum=str(fills_sum),
            )
            report.unresolved.append(
                UnresolvedOrder(
                    order_id=order.id.value,
                    client_order_id=order.client_order_id,
                    exchange=order.exchange,
                    reason=(f"per-fill sum {fills_sum} < aggregate {current} - possible missed fill event"),
                )
            )

    async def _resolve_and_flag_positions(
        self,
        *,
        report: ReconcileReport,
        now: Any,
        exposure_cutoff: Any,
    ) -> None:
        """For each UNKNOWN Position, load its Orders and decide."""
        async with self._uow_factory() as uow:
            unknown_positions = list(await uow.positions.list_by_state(PositionState.UNKNOWN))

        for position in unknown_positions:
            # Load this position's orders in a small UoW
            async with self._uow_factory() as uow:
                orders = list(await uow.orders.list_by_position(position.id))

            if not orders:  # pragma: no cover - defensive guard for orphan UNKNOWN position
                report.positions_flagged_for_review.append(
                    FlaggedPosition(
                        position_id=position.id,
                        symbol=position.symbol.value,
                        reason="no orders recorded for this UNKNOWN position",
                    )
                )
                continue

            if not all(o.state in TERMINAL_ORDER_STATES for o in orders):
                # Some orders still UNKNOWN/PENDING/etc - wait for next tick,
                # but not in silence if money is already on an exchange.
                open_fills = {o.leg_role for o in orders if o.state is OrderState.FILLED} & {
                    LegRole.OPEN_LONG,
                    LegRole.OPEN_SHORT,
                }
                unresolved_legs = [o for o in orders if o.state not in TERMINAL_ORDER_STATES]
                if open_fills and all(o.created_at < exposure_cutoff for o in unresolved_legs):
                    filled_leg = "LONG" if LegRole.OPEN_LONG in open_fills else "SHORT"
                    report.positions_flagged_for_review.append(
                        FlaggedPosition(
                            position_id=position.id,
                            symbol=position.symbol.value,
                            reason=(
                                f"{filled_leg} leg FILLED but hedge still unresolved on "
                                f"{', '.join(sorted({o.exchange.name for o in unresolved_legs}))} - "
                                "possible naked exposure, verify on the exchange"
                            ),
                        )
                    )
                continue

            # All terminal. Inspect whether any leg ended up FILLED.
            filled_roles = {o.leg_role for o in orders if o.state is OrderState.FILLED}
            has_long_fill = LegRole.OPEN_LONG in filled_roles
            has_short_fill = LegRole.OPEN_SHORT in filled_roles
            has_rollback_fill = LegRole.ROLLBACK_LONG in filled_roles or LegRole.ROLLBACK_SHORT in filled_roles

            if has_long_fill and has_short_fill:
                # Both legs filled but Position stayed UNKNOWN (e.g. a second
                # transport error before finalize). We have a real hedged
                # position on the exchange but no OPEN record.
                report.positions_flagged_for_review.append(
                    FlaggedPosition(
                        position_id=position.id,
                        symbol=position.symbol.value,
                        reason=("both legs FILLED but Position UNKNOWN - manual resurrection needed"),
                    )
                )
                continue

            if has_long_fill != has_short_fill:
                # One leg filled, the other did not. If a rollback leg also
                # filled, the naked leg got unwound - safe to FAIL.
                if has_rollback_fill:
                    await self._downgrade_unknown_to_failed(
                        position=position,
                        reason="naked leg rolled back post-UNKNOWN",
                        now=now,
                        report=report,
                    )
                    continue
                leg_present = "LONG" if has_long_fill else "SHORT"
                report.positions_flagged_for_review.append(
                    FlaggedPosition(
                        position_id=position.id,
                        symbol=position.symbol.value,
                        reason=(f"dangling {leg_present} leg on exchange; no matching hedge - close manually"),
                    )
                )
                continue

            # No fills at all - clean failure, safe to mark FAILED.
            await self._downgrade_unknown_to_failed(
                position=position,
                reason="all orders terminal without any fills",
                now=now,
                report=report,
            )

    async def _downgrade_unknown_to_failed(
        self,
        *,
        position: Position,
        reason: str,
        now: Any,
        report: ReconcileReport,
    ) -> None:
        position.resolve_unknown_to_failed(occurred_at=now, reason=reason)
        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            await uow.commit()
        report.positions_resolved_to_failed.append(position.id)
        logger.info(
            "position_resolved_to_failed",
            position_id=position.id.value,
            symbol=position.symbol.value,
            reason=reason,
        )

    async def _notify_summary(self, report: ReconcileReport) -> None:
        """Emit a Telegram summary if the tick resolved anything interesting."""
        if report.is_empty:
            return

        lines: list[str] = []
        if report.resolved:
            by_outcome: dict[OrderState, int] = {}
            for r in report.resolved:
                by_outcome[r.to_state] = by_outcome.get(r.to_state, 0) + 1
            summary = ", ".join(f"{k.value}={v}" for k, v in by_outcome.items())
            lines.append(f"Reconciled {len(report.resolved)} order(s): {summary}")
        if report.positions_resolved_to_failed:
            lines.append(f"Resolved {len(report.positions_resolved_to_failed)} UNKNOWN position(s) to FAILED")
        if report.positions_flagged_for_review:
            lines.append(f"⚠ {len(report.positions_flagged_for_review)} position(s) need manual review:")
            lines.extend(
                f"  · {fp.symbol} ({fp.position_id.value[:8]}): {fp.reason}"
                for fp in report.positions_flagged_for_review
            )
        if report.unresolved:
            # `unresolved` counts towards is_empty but had no line of its own:
            # a single order the venue keeps refusing to resolve then produced
            # an empty Telegram message every reconcile tick.
            lines.append(f"{len(report.unresolved)} order(s) still unresolved:")
            lines.extend(f"  · {u.exchange.name} {u.client_order_id[:8]}: {u.reason}" for u in report.unresolved[:5])

        if not lines:  # pragma: no cover - defensive: every branch above appends
            return
        severity = Severity.ERROR if report.positions_flagged_for_review else Severity.INFO
        await self._notifier.send(severity=severity, message="\n".join(lines))


@dataclass(frozen=True, slots=True)
class _ApplyResult:
    resolved: bool
    reason: str = ""
