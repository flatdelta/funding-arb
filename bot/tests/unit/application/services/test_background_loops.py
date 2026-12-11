"""Tests for BackgroundLoop, ReconcileLoop, MarginMonitorLoop, DailyPnlReportLoop."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from decimal import Decimal
from itertools import chain, cycle, repeat
from unittest.mock import AsyncMock

import pytest

from bot.application.ports.notifier import Severity
from bot.application.services.background_loops import (
    BackgroundLoop,
    BotHeartbeatLoop,
    DailyPnlReportLoop,
    FeeReconcileLoop,
    MarginMonitorLoop,
    ReconcileLoop,
)
from bot.application.use_cases.margin_monitor import MarginCheck, MarginStatus
from bot.application.use_cases.reconcile_order_fees import FeeReconcileReport
from bot.application.use_cases.reconcile_orders import ReconcileReport
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange
from bot.tests.unit.application._fakes.ports import FakeClock, FakeNotifier


ASTER = Exchange("aster")
BINANCE = Exchange("binance")


# BackgroundLoop base behavior


class TestBackgroundLoop:
    @pytest.mark.asyncio
    async def test_tick_fires_and_loop_exits_on_stop(self) -> None:
        counter = {"ticks": 0}

        async def tick() -> None:
            counter["ticks"] += 1

        notifier = FakeNotifier()
        loop = BackgroundLoop(
            name="test",
            interval_sec=0,  # tight loop
            tick=tick,
            notifier=notifier,
        )
        task = asyncio.create_task(loop.run())
        # Give it a few ticks then stop
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)
        assert counter["ticks"] >= 1

    @pytest.mark.asyncio
    async def test_exception_does_not_stop_loop(self) -> None:
        state = {"calls": 0}

        async def tick() -> None:
            state["calls"] += 1
            if state["calls"] < 3:
                raise RuntimeError("bang")

        notifier = FakeNotifier()
        loop = BackgroundLoop(
            name="test",
            interval_sec=0,
            tick=tick,
            notifier=notifier,
            alert_after_n_errors=2,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        # Loop survived past the failing ticks and ran at least once
        # successfully
        assert state["calls"] >= 3

    @pytest.mark.asyncio
    async def test_alert_sent_after_n_consecutive_errors(self) -> None:
        async def tick() -> None:
            raise RuntimeError("keep failing")

        notifier = FakeNotifier()
        loop = BackgroundLoop(
            name="flaky",
            interval_sec=0,
            tick=tick,
            notifier=notifier,
            alert_after_n_errors=2,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        # Exactly one alert fired (at the 2nd error), not one per tick
        alerts = [s for s in notifier.sent if s[0] is Severity.ERROR]
        assert len(alerts) == 1
        assert "flaky" in alerts[0][1]
        assert "consecutive failures" in alerts[0][1]

    @pytest.mark.asyncio
    async def test_cancellation_exits_cleanly(self) -> None:
        async def tick() -> None:
            await asyncio.sleep(10)

        notifier = FakeNotifier()
        loop = BackgroundLoop(name="slow", interval_sec=1, tick=tick, notifier=notifier)
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.01)
        task.cancel()
        # Loop catches CancelledError internally and returns cleanly so the
        # main runner can shut down without noisy tracebacks.
        await asyncio.wait_for(task, timeout=1.0)
        assert task.done() and not task.cancelled()


# ReconcileLoop


class TestReconcileLoop:
    @pytest.mark.asyncio
    async def test_tick_invokes_use_case(self) -> None:
        uc = AsyncMock()
        uc.execute = AsyncMock(return_value=ReconcileReport())
        notifier = FakeNotifier()
        rl = ReconcileLoop(
            use_case=uc,
            notifier=notifier,
            interval_sec=0,
        )
        task = asyncio.create_task(rl.run())
        await asyncio.sleep(0.02)
        rl.stop()
        await asyncio.wait_for(task, timeout=1.0)

        assert uc.execute.await_count >= 1


class TestBotHeartbeatLoop:
    @pytest.mark.asyncio
    async def test_tick_invokes_use_case(self) -> None:
        uc = AsyncMock()
        uc.execute = AsyncMock(return_value=None)
        bl = BotHeartbeatLoop(use_case=uc, notifier=FakeNotifier(), interval_sec=0)
        task = asyncio.create_task(bl.run())
        await asyncio.sleep(0.02)
        bl.stop()
        await asyncio.wait_for(task, timeout=1.0)
        assert uc.execute.await_count >= 1


# MarginMonitorLoop


def _make_check(*, safe: bool, reason: str = "margin_ratio=0.90 > 0.75") -> MarginCheck:
    status = MarginStatus(
        exchange=ASTER,
        balance=None,
        ratio=Decimal("0.90" if not safe else "0.10"),
        safe=safe,
        reason=None if safe else reason,
    )
    return MarginCheck(per_exchange=[status])


class TestMarginMonitorLoop:
    @pytest.mark.asyncio
    async def test_no_alert_when_always_safe(self) -> None:
        uc = AsyncMock()
        uc.check = AsyncMock(return_value=_make_check(safe=True))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        assert notifier.sent == []

    @pytest.mark.asyncio
    async def test_alert_on_transition_to_unsafe(self) -> None:
        # Use chain + repeat to build an INFINITE iterator: first call returns
        # safe, all subsequent calls return unsafe.
        safe = _make_check(safe=True)
        unsafe = _make_check(safe=False)
        uc = AsyncMock()
        uc.check = AsyncMock(side_effect=chain([safe], repeat(unsafe)))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        alerts = [s for s in notifier.sent if s[0] is Severity.ERROR]
        # Exactly one alert - edge-triggered
        assert len(alerts) == 1
        assert "Margin unsafe" in alerts[0][1]
        assert "aster" in alerts[0][1]

    @pytest.mark.asyncio
    async def test_info_on_transition_back_to_safe(self) -> None:
        # Start unsafe (3 ticks to be robust against race of loop.stop()) then
        # transition to safe forever.
        unsafe = _make_check(safe=False)
        safe = _make_check(safe=True)
        uc = AsyncMock()
        uc.check = AsyncMock(side_effect=chain([unsafe, unsafe, unsafe], repeat(safe)))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        alerts = [s[0] for s in notifier.sent]
        # Should see one ERROR (safe->unsafe) then one INFO (unsafe->safe)
        assert Severity.ERROR in alerts
        assert Severity.INFO in alerts

    @pytest.mark.asyncio
    async def test_flapping_produces_no_alerts(self) -> None:
        safe = _make_check(safe=True)
        unsafe = _make_check(safe=False)
        uc = AsyncMock()
        uc.check = AsyncMock(side_effect=cycle([safe, unsafe]))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        assert notifier.sent == []

    @pytest.mark.asyncio
    async def test_sustained_unsafe_alerts_once_then_reminds(self) -> None:
        """While unsafe persists: one alert, then only 'still unsafe' reminders each remind_interval (0
        here -> every tick past debounce); never a recovery message.
        """
        uc = AsyncMock()
        uc.check = AsyncMock(return_value=_make_check(safe=False))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(
            use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0, remind_interval_sec=0.0
        )

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        errors = [s[1] for s in notifier.sent if s[0] is Severity.ERROR]
        assert len(errors) >= 2
        assert "Margin unsafe" in errors[0]
        assert all("still unsafe (reminder)" in m for m in errors[1:])
        assert not any(s[0] is Severity.INFO for s in notifier.sent)

    @pytest.mark.asyncio
    async def test_new_blocking_venue_bypasses_cooldown(self) -> None:
        """A NEW venue joining the blocking set is materially new info and must alert immediately even
        inside the reminder cooldown.
        """
        okx = Exchange("okx")
        binance = Exchange("binance")
        okx_only = MarginCheck(
            per_exchange=[
                MarginStatus(
                    exchange=okx,
                    balance=None,
                    ratio=Decimal("0.90"),
                    safe=False,
                    reason="free_margin=358 < min 360",
                ),
            ]
        )
        both = MarginCheck(
            per_exchange=[
                MarginStatus(
                    exchange=okx,
                    balance=None,
                    ratio=Decimal("0.90"),
                    safe=False,
                    reason="free_margin=358 < min 360",
                ),
                MarginStatus(
                    exchange=binance,
                    balance=None,
                    ratio=Decimal("0.90"),
                    safe=False,
                    reason="free_margin=100 < min 360",
                ),
            ]
        )
        uc = AsyncMock()
        uc.check = AsyncMock(side_effect=chain([okx_only] * 5, repeat(both)))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        errors = [s[1] for s in notifier.sent if s[0] is Severity.ERROR]
        # one for okx, one more when binance joins - but no tick-spam
        assert len(errors) == 2
        assert "binance" in errors[1]

    @pytest.mark.asyncio
    async def test_recovery_requires_sustained_safe(self) -> None:
        """Recovery notice only after safe_rearm_ticks consecutive safe ticks - a brief safe dip inside
        an unsafe period stays silent.
        """
        unsafe = _make_check(safe=False)
        safe = _make_check(safe=True)
        uc = AsyncMock()
        # 5 unsafe -> alert; 2-safe blip (< rearm 3) -> no recovery; unsafe
        # again (still within alert, no new venue -> silent); then safe
        # forever.
        uc.check = AsyncMock(side_effect=chain([unsafe] * 5, [safe] * 2, [unsafe] * 5, repeat(safe)))
        notifier = FakeNotifier()
        loop = MarginMonitorLoop(use_case=uc, notifier=notifier, clock=FakeClock(), interval_sec=0, safe_rearm_ticks=3)

        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.03)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        errors = [s for s in notifier.sent if s[0] is Severity.ERROR]
        infos = [s for s in notifier.sent if s[0] is Severity.INFO]
        assert len(errors) == 1  # the blip re-arms nothing, the second unsafe run is suppressed
        assert len(infos) == 1  # exactly one recovery, from the final sustained safe run


# DailyPnlReportLoop


class _FakeTracker:
    """Stand-in for DailyPnLTracker - returns whatever the test sets."""

    def __init__(self, pnl: Money) -> None:
        self._pnl = pnl
        self.calls = 0

    async def pnl_today(self) -> Money:
        self.calls += 1
        return self._pnl


class TestDailyPnlReportLoop:
    """The cron must compute the next 23:00 UTC fire correctly, send a formatted PnL message via
    Notifier when it fires, and survive errors without losing the schedule.
    """

    def test_seconds_until_next_fire_today_when_before_hour(self) -> None:
        clock = FakeClock()
        clock.current = datetime(2026, 5, 8, 22, 0, 0, tzinfo=UTC)  # 22:00, fire at 23:00 today
        loop = DailyPnlReportLoop(
            tracker=_FakeTracker(Money(Decimal("0"))), notifier=FakeNotifier(), clock=clock, hour_utc=23
        )
        assert loop._seconds_until_next_fire() == 3600  # one hour

    def test_seconds_until_next_fire_tomorrow_when_after_hour(self) -> None:
        clock = FakeClock()
        clock.current = datetime(2026, 5, 8, 23, 30, 0, tzinfo=UTC)  # 30 min after fire time
        loop = DailyPnlReportLoop(
            tracker=_FakeTracker(Money(Decimal("0"))), notifier=FakeNotifier(), clock=clock, hour_utc=23
        )
        # Next fire at 23:00 tomorrow -> 23h30m away = 84600 sec
        assert loop._seconds_until_next_fire() == 84600

    def test_seconds_until_next_fire_exactly_at_hour_schedules_tomorrow(self) -> None:
        """If we land exactly on H:00:00, treat it as 'just past' and aim for tomorrow - avoids a
        tight-loop where back-to-back 'now' values both equal H:00 and the loop would try to fire
        twice.
        """
        clock = FakeClock()
        clock.current = datetime(2026, 5, 8, 23, 0, 0, tzinfo=UTC)
        loop = DailyPnlReportLoop(
            tracker=_FakeTracker(Money(Decimal("0"))), notifier=FakeNotifier(), clock=clock, hour_utc=23
        )
        assert loop._seconds_until_next_fire() == 86400  # exactly 24 h

    def test_invalid_hour_rejected(self) -> None:
        with pytest.raises(ValueError, match="hour_utc"):
            DailyPnlReportLoop(
                tracker=_FakeTracker(Money(Decimal("0"))),
                notifier=FakeNotifier(),
                clock=FakeClock(),
                hour_utc=24,
            )
        with pytest.raises(ValueError, match="hour_utc"):
            DailyPnlReportLoop(
                tracker=_FakeTracker(Money(Decimal("0"))),
                notifier=FakeNotifier(),
                clock=FakeClock(),
                hour_utc=-1,
            )

    @pytest.mark.asyncio
    async def test_fire_sends_formatted_message(self) -> None:
        """``_fire`` formats the PnL with sign + dollar formatting and emits a single INFO-severity
        notification.
        """
        tracker = _FakeTracker(Money(Decimal("12.34")))
        notifier = FakeNotifier()
        loop = DailyPnlReportLoop(tracker=tracker, notifier=notifier, clock=FakeClock(), hour_utc=23)
        await loop._fire()
        assert tracker.calls == 1
        assert len(notifier.sent) == 1
        severity, message = notifier.sent[0]
        assert severity == Severity.INFO
        assert "Daily PnL" in message
        assert "+$12.34" in message

    @pytest.mark.asyncio
    async def test_fire_negative_pnl_renders_minus(self) -> None:
        tracker = _FakeTracker(Money(Decimal("-45.67")))
        notifier = FakeNotifier()
        loop = DailyPnlReportLoop(tracker=tracker, notifier=notifier, clock=FakeClock(), hour_utc=23)
        await loop._fire()
        message = notifier.sent[0][1]
        assert "-$45.67" in message

    @pytest.mark.asyncio
    async def test_run_cancellation_exits_cleanly(self) -> None:
        """``run()`` exits without firing when cancelled before the next scheduled hour."""
        clock = FakeClock()
        clock.current = datetime(2026, 5, 8, 0, 30, 0, tzinfo=UTC)  # 22.5h until next fire
        tracker = _FakeTracker(Money(Decimal("0")))
        notifier = FakeNotifier()
        loop = DailyPnlReportLoop(tracker=tracker, notifier=notifier, clock=clock, hour_utc=23)

        task = asyncio.create_task(loop.run())
        # Yield once so the loop enters its sleep, then cancel.
        await asyncio.sleep(0)
        task.cancel()
        # Cancellation may propagate out of the loop's `await` cleanly or
        # surface as a CancelledError on the wait_for - both are fine, the
        # assertions below are the real check.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        # Cancelled mid-sleep - fire never ran.
        assert tracker.calls == 0
        assert notifier.sent == []


# FeeReconcileLoop


class TestFeeReconcileLoop:
    @pytest.mark.asyncio
    async def test_tick_invokes_use_case(self) -> None:
        uc = AsyncMock()
        uc.execute = AsyncMock(return_value=FeeReconcileReport())
        notifier = FakeNotifier()
        loop = FeeReconcileLoop(
            use_case=uc,
            notifier=notifier,
            interval_sec=0,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        assert uc.execute.await_count >= 1

    @pytest.mark.asyncio
    async def test_passes_min_age_to_use_case(self) -> None:
        """The configured min_order_age_sec must flow into the request DTO."""
        from datetime import timedelta as _td_alias

        uc = AsyncMock()
        uc.execute = AsyncMock(return_value=FeeReconcileReport())
        notifier = FakeNotifier()
        loop = FeeReconcileLoop(
            use_case=uc,
            notifier=notifier,
            interval_sec=0,
            min_order_age_sec=240,  # 4 min
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        assert uc.execute.await_count >= 1
        # First call's positional arg is the FeeReconcileRequest with the
        # configured min_order_age.
        call_args, _call_kwargs = uc.execute.call_args
        req = call_args[0]
        assert req.min_order_age == _td_alias(seconds=240)

    @pytest.mark.asyncio
    async def test_passes_stranded_lookback_to_use_case(self) -> None:
        """The stranded-fill window is a config knob, 0 disables it."""
        from datetime import timedelta as _td_alias

        uc = AsyncMock()
        uc.execute = AsyncMock(return_value=FeeReconcileReport())
        loop = FeeReconcileLoop(
            use_case=uc,
            notifier=FakeNotifier(),
            interval_sec=0,
            stranded_lookback_sec=3600,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.02)
        loop.stop()
        await asyncio.wait_for(task, timeout=1.0)

        call_args, _call_kwargs = uc.execute.call_args
        assert call_args[0].stranded_lookback == _td_alias(seconds=3600)
