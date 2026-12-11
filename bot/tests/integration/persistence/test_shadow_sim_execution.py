"""sim-execution against the real schema: mirrors are ordinary positions."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import text

from bot.application.ports.mirrored_execution import (
    LiveMirrorIdentity,
    MirrorClosed,
    MirrorOpened,
)
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.shadow.sim_execution import SimMirrorExecution
from bot.tests.unit.application._fakes.ports import FakeClock
from bot.tests.unit.infrastructure.shadow.test_sim_execution import _FakeExecutor


_NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)


def _port(uow_factory) -> SimMirrorExecution:
    return SimMirrorExecution(
        executor=_FakeExecutor(prices={"aster": Decimal("1.01"), "binance": Decimal("1.00")}),
        uow_factory=uow_factory,
        clock=FakeClock(current=_NOW),
    )


async def test_positions_persist_in_shadow_schema(uow_factory, session_factory) -> None:
    port = _port(uow_factory)
    identity = LiveMirrorIdentity(
        position_id="live-int-1",
        symbol=Symbol("ACEUSDT"),
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        long_quantity=Decimal("2.0"),
        short_quantity=Decimal("2.0"),
    )

    opened = await port.open_mirrored(identity)
    assert isinstance(opened, MirrorOpened)

    # The accrual loop's whole contract: the mirror is an ordinary open
    # position in the ordinary schema.
    async with uow_factory() as uow:
        open_rows = await uow.positions.list_open()
        assert [p.id for p in open_rows] == [PositionId("live-int-1")]
        stored = open_rows[0]
        assert stored.long_leg is not None and stored.long_leg.price.value == Decimal("1.01")

    closed = await port.close_mirrored("live-int-1", "max_hold_exceeded")
    assert isinstance(closed, MirrorClosed)

    async with session_factory() as session:
        trade = (
            (await session.execute(text("SELECT close_reason, quantity FROM trades WHERE position_id='live-int-1'")))
            .mappings()
            .one()
        )
    assert trade["close_reason"] == "max_hold_exceeded"
    assert Decimal(str(trade["quantity"])) == Decimal("2.0")

    # Re-read the sealed close through a fresh UoW: the stored exit prices
    # survive rehydration (the already-closed idempotent path).
    again = await port.close_mirrored("live-int-1", "max_hold_exceeded")
    assert isinstance(again, MirrorClosed) and again.already_closed
    assert again.long_exit_price == closed.long_exit_price
