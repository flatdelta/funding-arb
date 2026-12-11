"""ReconcileOrderFeesUseCase - periodically refresh fees on open positions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.fee_provider import FeeProvider
from bot.application.use_cases.open_position import reconcile_order_fees
from bot.di.types import UowFactory
from bot.domain.entities.order import Order
from bot.domain.entities.order_types import FeeSource, OrderState
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


# DTOs


@dataclass(frozen=True, slots=True)
class FeeReconcileRequest:
    """Tunables for one fee-reconcile sweep."""

    min_order_age: timedelta = field(default_factory=lambda: timedelta(minutes=3))
    # How far back the sweep reaches for fills that no OPEN position leads to
    # (rolled-back entries, FAILED half-opens). Zero disables that pass.
    stranded_lookback: timedelta = field(default_factory=lambda: timedelta(hours=24))


@dataclass(frozen=True, slots=True)
class ReconciledFee:
    """An order whose fees were touched by the sweep."""

    order_id: str
    client_order_id: str
    exchange: str
    from_source: str
    to_source: str
    from_fees: Decimal
    to_fees: Decimal


@dataclass(frozen=True, slots=True)
class FeeReconcileReport:
    """Outcome of one sweep across all OPEN positions."""

    reconciled: list[ReconciledFee] = field(default_factory=list)
    positions_updated: int = 0
    skipped_already_exchange: int = 0
    skipped_too_recent: int = 0
    skipped_no_gateway: int = 0
    failed_lookup: int = 0
    # Orders reached only through the stranded pass (no OPEN position).
    stranded_candidates: int = 0
    # Stranded orders left alone because their position is CLOSED - its trade
    # row already sealed the fee total, and a late upgrade here would leave the
    # two disagreeing.
    skipped_sealed: int = 0


# Use case


class ReconcileOrderFeesUseCase:
    """Refresh fees on OPEN positions' filled orders."""

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        gateways: Mapping[Exchange, ExchangeGateway],
        fee_provider: FeeProvider,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._gateways = gateways
        self._fee_provider = fee_provider
        self._clock = clock

    def _is_suspect_zero(self, order: Order) -> bool:
        """Is an EXCHANGE-sourced zero fee actually just "not indexed yet"?"""
        if order.fees_paid.amount != 0:
            return False
        try:
            schedule = self._fee_provider.get_fees(order.exchange)
        except Exception:  # pragma: no cover - static schedules; fail closed
            return False
        return schedule.taker.fraction > 0

    async def execute(self, request: FeeReconcileRequest | None = None) -> FeeReconcileReport:
        req = request or FeeReconcileRequest()
        now = self._clock.now()
        age_cutoff = now - req.min_order_age

        # 1. Collect candidate orders from open positions, grouped by position,
        #    plus the stranded fills no OPEN position leads to.
        candidates_by_position: dict[PositionId, list[Order]] = {}
        stranded: list[Order] = []
        skipped_sealed = 0
        async with self._uow_factory() as uow:
            open_positions = await uow.positions.list_open()
            for pos in open_positions:
                pos_orders = await uow.orders.list_by_position(pos.id)
                filtered = [o for o in pos_orders if o.state in (OrderState.FILLED, OrderState.PARTIAL)]
                if filtered:
                    candidates_by_position[pos.id] = filtered
            if req.stranded_lookback > timedelta(0):
                seen = {o.id for orders in candidates_by_position.values() for o in orders}
                # Position state per id, None for a row that was never written
                # (a clean rollback persists no Position at all).
                states: dict[PositionId, PositionState | None] = {}
                for order in await uow.orders.list_filled_since(since=now - req.stranded_lookback):
                    if order.id in seen:
                        continue
                    pid = order.position_id
                    if pid is None:
                        stranded.append(order)
                        continue
                    if pid not in states:
                        pos = await uow.positions.get(pid)
                        states[pid] = pos.state if pos is not None else None
                    state = states[pid]
                    if state is None or state is PositionState.FAILED:
                        stranded.append(order)
                    elif state is PositionState.CLOSED:
                        skipped_sealed += 1
                    # OPEN is the walk above; PENDING / UNKNOWN are still in
                    # flight and their use case owns the order object.

        # 2. Filter + reconcile each candidate; accumulate fee delta per position.
        reconciled: list[ReconciledFee] = []
        skipped_already_exchange = 0
        skipped_too_recent = 0
        skipped_no_gateway = 0
        failed_lookup = 0
        position_fee_deltas: dict[PositionId, Money] = {}

        async def _persist(o: Order) -> None:
            async with self._uow_factory() as uow:
                await uow.orders.save(o)
                await uow.commit()

        async def _reconcile_one(order: Order) -> ReconciledFee | None:
            """Skip or reconcile one order; the shared rules of both passes."""
            nonlocal skipped_already_exchange, skipped_too_recent, skipped_no_gateway, failed_lookup
            if order.fees_source is FeeSource.EXCHANGE and not self._is_suspect_zero(order):
                skipped_already_exchange += 1
                return None
            if order.filled_at is None or order.filled_at > age_cutoff:
                # filled_at is always set by mark_filled, so the None branch is
                # defensive - but we count it as "too recent" rather than
                # crash.
                skipped_too_recent += 1
                return None
            gateway = self._gateways.get(order.exchange)
            if gateway is None:
                logger.warning(
                    "fee_reconcile_no_gateway",
                    exchange=order.exchange.name,
                    order_id=order.id.value,
                )
                skipped_no_gateway += 1
                return None

            from_source = order.fees_source.value
            from_fees = order.fees_paid.amount

            try:
                await reconcile_order_fees(
                    order=order,
                    gateway=gateway,
                    fee_provider=self._fee_provider,
                    clock=self._clock,
                    persist_order=_persist,
                )
            except Exception:
                logger.exception(
                    "fee_reconcile_failed",
                    order_id=order.id.value,
                    exchange=order.exchange.name,
                )
                failed_lookup += 1
                return None

            if order.fees_source.value == from_source and order.fees_paid.amount == from_fees:
                return None
            return ReconciledFee(
                order_id=order.id.value,
                client_order_id=order.client_order_id,
                exchange=order.exchange.name,
                from_source=from_source,
                to_source=order.fees_source.value,
                from_fees=from_fees,
                to_fees=order.fees_paid.amount,
            )

        for position_id, candidates in candidates_by_position.items():
            for order in candidates:
                change = await _reconcile_one(order)
                if change is None:
                    continue
                reconciled.append(change)
                delta_amount = change.to_fees - change.from_fees
                if (
                    delta_amount != 0
                ):  # pragma: no branch - delta=0 only when source changed without amount change (rare; aggregate stays correct either way)
                    prev = position_fee_deltas.get(position_id, Money.zero())
                    position_fee_deltas[position_id] = Money(prev.amount + delta_amount)

        # Stranded fills have no OPEN aggregate to keep in step: the order row
        # is the record (the failed-entry friction endpoint and the ledger's
        # `attempt` line read orders, not positions).
        for order in stranded:
            change = await _reconcile_one(order)
            if change is None:
                continue
            reconciled.append(change)
            logger.info(
                "stranded_order_fees_reconciled",
                order_id=change.order_id,
                exchange=change.exchange,
                leg_role=order.leg_role.value,
                from_source=change.from_source,
                to_source=change.to_source,
                fees_paid=str(change.to_fees),
            )

        # 3. Propagate per-position fee deltas to the Position aggregate. API and
        # dashboards read positions.fees_paid_usd, not sum(orders.fees_paid_usd),
        # so without this step the order-level reconcile would still leave
        # /positions/open showing total_fees_usd=0 (the original bug). Done in
        # separate UoWs so we don't hold a write transaction across gateway
        # calls. If a position has closed mid-sweep, ClosePositionUseCase has
        # already sealed its fee aggregate - log and skip.
        positions_updated = 0
        for pid, delta in position_fee_deltas.items():
            if delta.amount == 0:  # pragma: no cover - filtered above
                continue
            async with self._uow_factory() as uow:
                pos = await uow.positions.get(pid)
                if (
                    pos is None
                ):  # pragma: no cover - defensive: position came from list_open() seconds earlier, deletion in between is a partial-migration anomaly we just log
                    logger.warning(
                        "fee_reconcile_position_missing",
                        position_id=pid.value,
                    )
                    continue
                if pos.state is not PositionState.OPEN:
                    logger.info(
                        "fee_reconcile_position_not_open",
                        position_id=pid.value,
                        state=pos.state.value,
                        delta=str(delta.amount),
                    )
                    continue
                await uow.positions.refresh_fees_from_orders(pid)
                await uow.commit()
                positions_updated += 1
                logger.info(
                    "position_fees_reconciled",
                    position_id=pid.value,
                    delta=str(delta.amount),
                    total_fees=str(pos.fees_paid.amount),
                )

        return FeeReconcileReport(
            reconciled=reconciled,
            positions_updated=positions_updated,
            skipped_already_exchange=skipped_already_exchange,
            skipped_too_recent=skipped_too_recent,
            skipped_no_gateway=skipped_no_gateway,
            failed_lookup=failed_lookup,
            stranded_candidates=len(stranded),
            skipped_sealed=skipped_sealed,
        )


__all__ = [
    "FeeReconcileReport",
    "FeeReconcileRequest",
    "ReconcileOrderFeesUseCase",
    "ReconciledFee",
]
