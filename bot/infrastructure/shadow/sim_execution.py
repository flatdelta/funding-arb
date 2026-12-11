"""sim-execution - the mirror's executor, a facade over the dry engine."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import structlog

from bot.application.ports.clock import Clock
from bot.application.ports.executor import ExecutorPort, LegExecutionResult
from bot.application.ports.mirrored_execution import (
    LiveMirrorIdentity,
    MirrorClosed,
    MirrorOpened,
    Unquotable,
)
from bot.application.ports.trade_repository import TradeRecord
from bot.application.services.maker_execution_policy import LegSpec, MakerConfig
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import ExchangePair


_log = structlog.get_logger("bot.shadow.sim_execution")

# Maker path OFF: the v1 fill model is "immediate taker at current mid", the
# same synthesis the dry bot uses on its kill-switch path. The mirror must
# never wait for a passive fill - live already filled.
_MIRROR_EXEC_CONFIG = MakerConfig(enabled=False, fallback_to_market=True)

# The mirror copies live's numbers instead of measuring its own slippage - the
# slippage axes belong to comparison-record.
_ZERO_SLIPPAGE = SlippagePct.zero()


def _vwap(result: LegExecutionResult) -> Decimal:
    total_qty = sum((f.qty for f in result.fills), Decimal(0))
    if total_qty == 0:
        return Decimal(0)
    return sum((f.price * f.qty for f in result.fills), Decimal(0)) / total_qty


class SimMirrorExecution:
    """MirroredExecution over the dry engine (structural conformance)."""

    def __init__(
        self,
        *,
        executor: ExecutorPort,
        uow_factory: Any,
        clock: Clock,
    ) -> None:
        self._executor = executor
        self._uow_factory = uow_factory
        self._clock = clock

    # open

    async def open_mirrored(self, identity: LiveMirrorIdentity) -> MirrorOpened | Unquotable:
        pid = PositionId(identity.position_id)
        async with self._uow_factory() as uow:
            existing = await uow.positions.get(pid)
            if existing is not None:
                long_leg, short_leg = existing.long_leg, existing.short_leg
                assert long_leg is not None and short_leg is not None
                assert existing.opened_at is not None
                return MirrorOpened(
                    position_id=identity.position_id,
                    long_fill_price=long_leg.price.value,
                    short_fill_price=short_leg.price.value,
                    entry_fees_usd=existing.fees_paid.amount,
                    opened_at=existing.opened_at,
                    already_existed=True,
                )

        long_res, short_res = await self._executor.execute_paired(
            LegSpec(
                side=Side.LONG,
                symbol=identity.symbol,
                exchange=identity.long_exchange,
                quantity=Quantity(identity.long_quantity),
            ),
            LegSpec(
                side=Side.SHORT,
                symbol=identity.symbol,
                exchange=identity.short_exchange,
                # LegSpec carries magnitude; direction lives in `side` (same
                # convention as the open/close use cases).
                quantity=Quantity(identity.short_quantity),
            ),
            _MIRROR_EXEC_CONFIG,
        )
        blind = _blind_leg(long_res, short_res)
        if blind is not None:
            # Half-mirrors are never created: nothing was persisted yet.
            # warning, not info: this repeats every reconcile pass for as long
            # as the venue stays unquotable, and each pass is a live trade the
            # shadow book cannot speak about.
            _log.warning(
                "mirror_open_unquotable",
                position_id=identity.position_id,
                symbol=str(identity.symbol),
                venue=blind,
            )
            return Unquotable(venue=blind)

        now = self._clock.now()
        position = Position(
            id=pid,
            symbol=identity.symbol,
            pair=ExchangePair(
                long_exchange=identity.long_exchange,
                short_exchange=identity.short_exchange,
                dex_side=None,
            ),
        )
        position.open(
            long_fill=LegFill(
                exchange=identity.long_exchange.name,
                side=Side.LONG,
                quantity=Quantity(identity.long_quantity),
                price=Price(_vwap(long_res)),
            ),
            short_fill=LegFill(
                exchange=identity.short_exchange.name,
                side=Side.SHORT,
                quantity=Quantity(-identity.short_quantity),
                price=Price(_vwap(short_res)),
            ),
            entry_slippage=_ZERO_SLIPPAGE,
            occurred_at=now,
        )
        entry_fees = Money(long_res.total_fees_usd + short_res.total_fees_usd)
        if entry_fees.amount != 0:
            position.record_fees(amount=entry_fees, occurred_at=now)

        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            await uow.commit()
        _log.info(
            "mirror_opened",
            position_id=identity.position_id,
            symbol=identity.symbol.value,
            long_price=str(_vwap(long_res)),
            short_price=str(_vwap(short_res)),
        )
        return MirrorOpened(
            position_id=identity.position_id,
            long_fill_price=_vwap(long_res),
            short_fill_price=_vwap(short_res),
            entry_fees_usd=entry_fees.amount,
            opened_at=now,
        )

    async def open_mirror_ids(self) -> list[str]:
        async with self._uow_factory() as uow:
            return [p.id.value for p in await uow.positions.list_open()]

    # close

    async def close_mirrored(self, position_id: str, live_reason: str) -> MirrorClosed | Unquotable | None:
        pid = PositionId(position_id)
        async with self._uow_factory() as uow:
            position = await uow.positions.get(pid)
        if position is None:
            return None
        if position.is_closed:
            return _closed_from_state(position, already=True)

        long_leg, short_leg = position.long_leg, position.short_leg
        assert long_leg is not None and short_leg is not None
        unwind_qty = Quantity(long_leg.quantity.abs)
        long_res, short_res = await self._executor.execute_paired(
            LegSpec(
                side=Side.SHORT,
                symbol=position.symbol,
                exchange=position.pair.long_exchange,
                quantity=unwind_qty,
                reduce_only=True,
            ),
            LegSpec(
                side=Side.LONG,
                symbol=position.symbol,
                exchange=position.pair.short_exchange,
                quantity=unwind_qty,
                reduce_only=True,
            ),
            _MIRROR_EXEC_CONFIG,
        )
        blind = _blind_leg(long_res, short_res)
        if blind is not None:
            # The mirror stays open; the lifecycle's next reconcile retries.
            _log.info("mirror_close_unquotable", position_id=position_id, venue=blind)
            return Unquotable(venue=blind)

        now = self._clock.now()
        exit_fees = Money(long_res.total_fees_usd + short_res.total_fees_usd)
        if exit_fees.amount != 0:
            position.record_fees(amount=exit_fees, occurred_at=now)
        position.close(
            long_exit_price=Price(_vwap(long_res)),
            short_exit_price=Price(_vwap(short_res)),
            reason=_exit_reason(live_reason),
            occurred_at=now,
        )

        async with self._uow_factory() as uow:
            await uow.positions.save(position)
            assert position.closed_at is not None and position.opened_at is not None
            assert position.long_exit_price is not None and position.short_exit_price is not None
            await uow.trades.append(
                TradeRecord(
                    position_id=position.id,
                    symbol=position.symbol,
                    long_exchange=position.pair.long_exchange,
                    short_exchange=position.pair.short_exchange,
                    opened_at=position.opened_at,
                    closed_at=position.closed_at,
                    long_entry_price=long_leg.price,
                    long_exit_price=position.long_exit_price,
                    short_entry_price=short_leg.price,
                    short_exit_price=position.short_exit_price,
                    quantity=unwind_qty,
                    funding_received=position.funding_received,
                    realized_pnl=position.realized_pnl(),
                    total_fees=position.fees_paid,
                    close_reason=_exit_reason(live_reason),
                )
            )
            await uow.commit()
        _log.info("mirror_closed", position_id=position_id, reason=live_reason)
        return _closed_from_state(position, already=False)


def _blind_leg(long_res: LegExecutionResult, short_res: LegExecutionResult) -> str | None:
    if long_res.outcome != "filled":
        return long_res.leg.exchange.name
    if short_res.outcome != "filled":
        return short_res.leg.exchange.name
    return None


def _exit_reason(live_reason: str) -> ExitReason:
    try:
        return ExitReason(live_reason)
    except ValueError:
        return ExitReason.MANUAL


def _closed_from_state(position: Position, *, already: bool) -> MirrorClosed:
    assert position.closed_at is not None
    assert position.long_exit_price is not None and position.short_exit_price is not None
    return MirrorClosed(
        position_id=position.id.value,
        long_exit_price=position.long_exit_price.value,
        short_exit_price=position.short_exit_price.value,
        funding_received_usd=position.funding_received.amount,
        fees_paid_usd=position.fees_paid.amount,
        realized_pnl_usd=position.realized_pnl().amount,
        closed_at=position.closed_at,
        already_closed=already,
    )
