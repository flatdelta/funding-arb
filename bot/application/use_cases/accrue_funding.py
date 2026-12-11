"""For each OPEN position, query both exchanges for cumulative funding received on the hedged symbol
since the leg was opened. If the exchange reports more funding than we've already recorded, record
the delta via position.accrue_funding().
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.application.ports.event_bus import EventBus
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.funding_ledger import FundingLedger
from bot.application.ports.position_repository import PositionRepository
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


# Result


@dataclass(frozen=True, slots=True)
class AccrueFundingResult:
    accrued_count: int
    total_amount: Money
    skipped: int


# Use case


class AccrueFundingUseCase:
    def __init__(
        self,
        *,
        uow_factory: Callable[..., Any],
        positions: PositionRepository,
        gateways: Mapping[Exchange, ExchangeGateway],
        ledger: FundingLedger,
        event_bus: EventBus,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._positions = positions
        self._gateways = gateways
        self._ledger = ledger
        self._event_bus = event_bus
        self._clock = clock

    async def execute(self) -> AccrueFundingResult:
        open_positions = await self._positions.list_open()
        if not open_positions:
            return AccrueFundingResult(accrued_count=0, total_amount=Money.zero(), skipped=0)

        count = 0
        total = Money.zero()
        skipped = 0
        all_events = []

        for pos in open_positions:
            try:
                delta = await self._reconcile_position(pos)
            except Exception as exc:  # pragma: no cover - per-position accrual error path
                logger.warning("accrue_failed", symbol=str(pos.symbol), error=repr(exc))
                skipped += 1
                continue
            if delta.amount != 0:
                count += 1
                total = total + delta
                all_events.extend(pos.pull_events())

        if all_events:
            await self._event_bus.publish(all_events)

        return AccrueFundingResult(accrued_count=count, total_amount=total, skipped=skipped)

    # internals

    async def _read_leg(self, gw: ExchangeGateway, *, pos: Position, leg_order_id: str) -> Money:
        """Cumulative funding this venue reports for the position so far."""
        cumulative: Money = await gw.get_funding_payment_since(
            symbol=pos.symbol,
            since_exchange_order_id=leg_order_id,
            position_opened_at=pos.opened_at,
        )
        return cumulative

    async def _reconcile_position(self, pos: Position) -> Money:
        """For each leg of `pos`, compare exchange-reported total funding with what's already in the
        ledger; accrue the delta into the position and save.
        """
        if not pos.is_open or pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - half-open guard
            return Money.zero()

        pair = pos.pair
        now = self._clock.now()
        total_delta = Money.zero()
        unreadable: list[str] = []

        # Pair each leg's exchange with its own LegFill so we can pass the
        # correct reference order id per leg.
        legs: tuple[tuple[Exchange, LegFill], ...] = (
            (pair.long_exchange, pos.long_leg),
            (pair.short_exchange, pos.short_leg),
        )

        async with self._uow_factory() as uow:
            # Legs are evaluated in sequence because Position is mutable;
            # trying to accrue concurrently would race on the aggregate.
            for leg_exchange, leg in legs:
                gw = self._gateways.get(leg_exchange)
                if gw is None:  # pragma: no cover - missing-gateway guard
                    continue

                # Fall back to empty string when the id is missing on legacy
                # rows (written before migration 0003). The live gateway guards
                # treat empty/None as "nothing to query" and return
                # Money.zero(), which is the correct legacy behaviour - we
                # don't know where to start counting, so we don't count.
                leg_order_id = leg.exchange_order_id or ""

                try:
                    cumulative = await self._read_leg(gw, pos=pos, leg_order_id=leg_order_id)
                except Exception as exc:
                    # A leg we cannot READ must not erase a leg we can. This
                    # used to propagate out of the loop and out of the UoW, so
                    # the other leg's ledger write rolled back and the position
                    # reported funding 0 - a zero indistinguishable, from
                    # outside, from "nothing has settled yet".
                    unreadable.append(leg_exchange.name)
                    logger.warning(
                        "funding_leg_unreadable",
                        position_id=pos.id.value,
                        symbol=str(pos.symbol),
                        exchange=leg_exchange.name,
                        leg_side=leg.side.value,
                        error=repr(exc)[:300],
                        note="this leg's funding is UNKNOWN, not zero",
                    )
                    continue
                already_recorded = await self._ledger.get_recorded(
                    position_id=pos.id,
                    exchange=leg_exchange,
                )
                delta = cumulative - already_recorded
                if delta.amount == 0:
                    continue

                # Per-leg accrual log: makes interval-handling and
                # sign-convention bugs auditable from the log stream alone (no
                # DB queries needed). Fields chosen so the invariant
                # "short_leg.delta>=0 when funding rate>0, long_leg.delta<=0
                # when funding rate>0" can be checked at a glance.
                logger.info(
                    "funding_leg_accrued",
                    position_id=pos.id.value,
                    symbol=str(pos.symbol),
                    exchange=leg_exchange.name,
                    leg_side=leg.side.value,
                    cumulative_usd=str(cumulative.amount),
                    already_recorded_usd=str(already_recorded.amount),
                    delta_usd=str(delta.amount),
                    leg_order_id=leg_order_id or None,
                )

                pos.accrue_funding(
                    exchange=leg_exchange.name,
                    amount=delta,
                    occurred_at=now,
                )
                await self._ledger.set_recorded(
                    position_id=pos.id,
                    exchange=leg_exchange,
                    amount=cumulative,
                )
                total_delta = total_delta + delta

            if unreadable:
                # The position's funding column is now a projection of an
                # INCOMPLETE ledger.
                logger.warning(
                    "funding_incomplete_for_position",
                    position_id=pos.id.value,
                    symbol=str(pos.symbol),
                    unreadable_legs=unreadable,
                    recorded_legs=[e.name for e, _ in legs if e.name not in unreadable],
                )
            if total_delta.amount != 0:
                # Do not save the whole Position: that would write back this
                # object's fee total too, reverting whatever the fee loop
                # accrued since we loaded it.
                await uow.positions.refresh_funding_from_ledger(pos.id)
            await uow.commit()

        return total_delta
