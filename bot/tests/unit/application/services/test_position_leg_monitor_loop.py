"""Tests for PositionLegMonitorLoop."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.ports.notifier import Severity
from bot.application.services.background_loops import PositionLegMonitorLoop
from bot.application.use_cases.monitor_position_legs import VanishedLeg
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import FakeNotifier


ASTER = Exchange("aster")
OKX = Exchange("okx")
NOW = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)


def _position(sym: str = "BTCUSDT") -> Position:
    pos = Position.new(
        symbol=Symbol(sym),
        pair=ExchangePair(long_exchange=ASTER, short_exchange=OKX, dex_side=ExchangeKind.DEX),
    )
    pos.open(
        long_fill=LegFill(exchange="aster", side=Side.LONG, quantity=Quantity(Decimal("1")), price=Price.of("100")),
        short_fill=LegFill(exchange="okx", side=Side.SHORT, quantity=Quantity(Decimal("-1")), price=Price.of("100")),
        entry_slippage=SlippagePct.zero(),
        occurred_at=NOW,
    )
    return pos


def _vanished(pos: Position, *, both: bool = False, missing: Exchange = OKX) -> VanishedLeg:
    return VanishedLeg(position=pos, missing_exchange=missing, both_missing=both)


class _ScriptedUC:
    """Returns a pre-scripted list[VanishedLeg] per execute() call."""

    def __init__(self, frames: list[list[VanishedLeg]]) -> None:
        self._frames = frames
        self.calls = 0

    async def execute(self) -> list[VanishedLeg]:
        frame = self._frames[self.calls] if self.calls < len(self._frames) else []
        self.calls += 1
        return frame


def _loop(uc: _ScriptedUC, notifier: FakeNotifier, *, threshold: int = 3) -> PositionLegMonitorLoop:
    return PositionLegMonitorLoop(
        use_case=uc,  # type: ignore[arg-type]
        notifier=notifier,
        interval_sec=300,
        consecutive_misses=threshold,
    )


@pytest.mark.asyncio
async def test_no_alert_below_threshold():
    pos = _position()
    notifier = FakeNotifier()
    loop = _loop(_ScriptedUC([[_vanished(pos)], [_vanished(pos)]]), notifier, threshold=3)

    await loop._tick()  # miss=1
    await loop._tick()  # miss=2

    assert notifier.sent == []


@pytest.mark.asyncio
async def test_alert_fires_once_at_threshold_then_not_again():
    pos = _position()
    notifier = FakeNotifier()
    frames = [[_vanished(pos)] for _ in range(4)]
    loop = _loop(_ScriptedUC(frames), notifier, threshold=3)

    for _ in range(4):
        await loop._tick()  # miss 1,2,3(alert),4(no re-alert)

    assert len(notifier.sent) == 1
    severity, message = notifier.sent[0]
    assert severity is Severity.ERROR
    assert "leg on okx" in message
    assert "BTCUSDT" in message


@pytest.mark.asyncio
async def test_both_missing_scope_in_message():
    pos = _position()
    notifier = FakeNotifier()
    loop = _loop(_ScriptedUC([[_vanished(pos, both=True)]]), notifier, threshold=1)

    await loop._tick()  # threshold=1 -> immediate alert

    assert "BOTH legs" in notifier.sent[0][1]


@pytest.mark.asyncio
async def test_recovery_after_alert_sends_info_and_resets():
    pos = _position()
    notifier = FakeNotifier()
    loop = _loop(_ScriptedUC([[_vanished(pos)], []]), notifier, threshold=1)

    await loop._tick()  # alert
    await loop._tick()  # recovered

    assert len(notifier.sent) == 2
    assert notifier.sent[0][0] is Severity.ERROR
    assert notifier.sent[1][0] is Severity.INFO
    assert "BTCUSDT" in notifier.sent[1][1]


@pytest.mark.asyncio
async def test_recovery_without_prior_alert_is_silent():
    pos = _position()
    notifier = FakeNotifier()
    loop = _loop(_ScriptedUC([[_vanished(pos)], []]), notifier, threshold=3)

    await loop._tick()  # miss=1, below threshold, no alert
    await loop._tick()  # recovered, but never alerted -> silent

    assert notifier.sent == []


@pytest.mark.asyncio
async def test_run_ticks_then_stops():
    pos = _position()
    notifier = FakeNotifier()
    loop = _loop(_ScriptedUC([[_vanished(pos, both=True)]]), notifier, threshold=1)

    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.05)  # let the first tick fire
    loop.stop()
    await asyncio.wait_for(task, timeout=1.0)

    assert any(s is Severity.ERROR for s, _ in notifier.sent)


def _unquotable(pos: Position, *, missing: Exchange = OKX) -> VanishedLeg:
    return VanishedLeg(
        position=pos,
        missing_exchange=missing,
        both_missing=False,
        reason="unquotable",
        detail='BadRequest phemex {"code":6001,"message":"invalid argument"}',
    )


@pytest.mark.asyncio
async def test_unquotable_waits_longer_than_a_vanish_then_pages():
    pos = _position()
    notifier = FakeNotifier()
    uc = _ScriptedUC([[_unquotable(pos)] for _ in range(4)])
    loop = PositionLegMonitorLoop(
        use_case=uc,
        notifier=notifier,
        consecutive_misses=2,
        unquotable_misses=4,
    )

    for _ in range(3):
        await loop._tick()
    assert notifier.sent == []

    await loop._tick()

    assert len(notifier.sent) == 1
    severity, message = notifier.sent[0]
    assert severity is Severity.ERROR
    # The venue never said "delisted", so neither do we - but the words it did
    # say travel with the alert.
    assert "unquotable" in message.lower()
    assert "delisting" not in message.lower()
    assert "6001" in message


@pytest.mark.asyncio
async def test_unquotable_alert_fires_once_and_recovers():
    pos = _position()
    notifier = FakeNotifier()
    uc = _ScriptedUC([[_unquotable(pos)], [_unquotable(pos)], [], []])
    loop = PositionLegMonitorLoop(use_case=uc, notifier=notifier, unquotable_misses=2)

    await loop._tick()
    await loop._tick()
    await loop._tick()
    await loop._tick()

    assert len(notifier.sent) == 2
    assert notifier.sent[1][0] is Severity.INFO
