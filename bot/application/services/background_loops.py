"""Background loops - long-running async tasks that tick on fixed intervals alongside the main scanner
loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.application.ports.notifier import Notifier, Severity
from bot.application.services.maker_kill_switch import MakerKillSwitchMonitor
from bot.application.use_cases.daily_pnl import DailyPnLTracker
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.application.use_cases.monitor_position_legs import REASON_UNQUOTABLE, MonitorPositionLegsUseCase
from bot.application.use_cases.reconcile_order_fees import (
    FeeReconcileRequest,
    ReconcileOrderFeesUseCase,
)
from bot.application.use_cases.reconcile_orders import (
    ReconcileOrdersUseCase,
    ReconcileRequest,
)
from bot.application.use_cases.write_bot_heartbeat import WriteBotHeartbeatUseCase
from bot.application.use_cases.write_gate_state import WriteGateStateUseCase


logger = get_logger()


class BackgroundLoop:
    """Generic interval-driven async loop with exception handling."""

    def __init__(
        self,
        *,
        name: str,
        interval_sec: int,
        tick: Callable[[], Awaitable[None]],
        notifier: Notifier,
        alert_after_n_errors: int = 3,
    ) -> None:
        self._name = name
        self._interval = interval_sec
        self._tick = tick
        self._notifier = notifier
        self._alert_after = alert_after_n_errors
        self._running = True
        self._consecutive_errors = 0

    async def run(self) -> None:
        logger.info("loop_started", loop=self._name, interval_sec=self._interval)
        while self._running:
            try:
                await self._tick()
                self._consecutive_errors = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._consecutive_errors += 1
                logger.exception(
                    "loop_tick_failed",
                    loop=self._name,
                    consecutive_errors=self._consecutive_errors,
                )
                if self._consecutive_errors == self._alert_after:
                    await self._notifier.send(
                        severity=Severity.ERROR,
                        message=(
                            f"{self._name} loop: {self._consecutive_errors} "
                            f"consecutive failures. Latest: "
                            f"{type(exc).__name__}: {str(exc)[:200]}"
                        ),
                    )
            try:
                await asyncio.sleep(self._interval)
            except asyncio.CancelledError:
                break
        logger.info("loop_stopped", loop=self._name)

    def stop(self) -> None:
        """Signal the loop to exit after the current tick."""
        self._running = False


# Reconcile loop


class ReconcileLoop:
    """Calls ReconcileOrdersUseCase every `interval_sec` seconds."""

    def __init__(
        self,
        *,
        use_case: ReconcileOrdersUseCase,
        notifier: Notifier,
        interval_sec: int = 180,
        grace_period_sec: int = 30,
        not_found_grace_sec: int = 300,
    ) -> None:
        self._uc = use_case
        self._request = ReconcileRequest(
            grace_period=_td(grace_period_sec),
            not_found_grace_period=_td(not_found_grace_sec),
        )
        self._loop = BackgroundLoop(
            name="reconcile",
            interval_sec=interval_sec,
            tick=self._tick,
            notifier=notifier,
        )

    async def _tick(self) -> None:
        await self._uc.execute(self._request)

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Margin monitor loop


class MarginMonitorLoop:
    """Calls MarginMonitorUseCase every `interval_sec` seconds and sends a Telegram alert when an
    exchange crosses the threshold.
    """

    def __init__(
        self,
        *,
        use_case: MarginMonitorUseCase,
        notifier: Notifier,
        clock: Clock,
        interval_sec: int = 60,
        unsafe_debounce_ticks: int = 3,
        safe_rearm_ticks: int = 30,
        remind_interval_sec: float = 6 * 3600,
    ) -> None:
        self._uc = use_case
        self._notifier = notifier
        self._clock = clock
        self._unsafe_debounce_ticks = unsafe_debounce_ticks
        self._safe_rearm_ticks = safe_rearm_ticks
        self._remind_interval_sec = remind_interval_sec
        self._unsafe_streak = 0
        self._safe_streak = 0
        self._alert_active = False
        self._alerted_venues: frozenset[str] = frozenset()
        self._last_alert_at: datetime | None = None
        self._loop = BackgroundLoop(
            name="margin_monitor",
            interval_sec=interval_sec,
            tick=self._tick,
            notifier=notifier,
        )

    async def _tick(self) -> None:
        check = await self._uc.check()

        if check.all_safe:
            self._safe_streak += 1
            self._unsafe_streak = 0
            if self._alert_active and self._safe_streak >= self._safe_rearm_ticks:
                await self._notifier.send(
                    severity=Severity.INFO,
                    message="✓ Margin back to safe on all exchanges",
                )
                self._alert_active = False
                self._alerted_venues = frozenset()
                self._last_alert_at = None
            return

        self._unsafe_streak += 1
        self._safe_streak = 0
        if self._unsafe_streak < self._unsafe_debounce_ticks:
            return

        venues = frozenset(r.split(":", 1)[0].strip() for r in check.blocking_reasons)
        now = self._clock.now()
        new_venues = venues - self._alerted_venues
        reminder_due = (
            self._alert_active
            and self._last_alert_at is not None
            and (now - self._last_alert_at).total_seconds() >= self._remind_interval_sec
        )
        if self._alert_active and not new_venues and not reminder_due:
            return

        reasons = "\n  · ".join(check.blocking_reasons) or "(unknown)"
        header = "⚠ Margin still unsafe (reminder)" if self._alert_active and not new_venues else "⚠ Margin unsafe"
        await self._notifier.send(
            severity=Severity.ERROR,
            message=f"{header}:\n  · {reasons}",
        )
        self._alert_active = True
        self._alerted_venues = venues
        self._last_alert_at = now

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Position leg monitor loop


class PositionLegMonitorLoop:
    """Runtime delisting / vanished-leg monitor."""

    def __init__(
        self,
        *,
        use_case: MonitorPositionLegsUseCase,
        notifier: Notifier,
        interval_sec: int = 300,
        consecutive_misses: int = 3,
        unquotable_misses: int = 24,
    ) -> None:
        self._uc = use_case
        self._threshold = consecutive_misses
        # An ambiguous refusal needs to persist before it pages: at the 300s
        # default this is two hours. It is not a way to stay quiet - phemex
        # refused 3546 times over seven days and nothing ever escalated,
        # because an unclassifiable refusal was counted as "fine" rather than
        # counted at all.
        self._unquotable_threshold = unquotable_misses
        self._miss_counts: dict[str, int] = {}
        self._alerted: dict[str, str] = {}  # position id -> symbol (for recovery msg)
        self._notifier = notifier
        self._loop = BackgroundLoop(
            name="position_leg_monitor",
            interval_sec=interval_sec,
            tick=self._tick,
            notifier=notifier,
        )

    async def _tick(self) -> None:
        vanished = await self._uc.execute()
        seen: set[str] = set()
        for v in vanished:
            pid = str(v.position.id)
            seen.add(pid)
            self._miss_counts[pid] = self._miss_counts.get(pid, 0) + 1
            unquotable = v.reason == REASON_UNQUOTABLE
            threshold = self._unquotable_threshold if unquotable else self._threshold
            if self._miss_counts[pid] >= threshold and pid not in self._alerted:
                self._alerted[pid] = str(v.position.symbol)
                scope = "BOTH legs" if v.both_missing else f"leg on {v.missing_exchange.name}"
                if unquotable:
                    # Deliberately not called a delisting: the venue never said
                    # so.
                    message = (
                        f"⚠ Position leg unquotable: {v.position.symbol} - {scope} "
                        f"has refused every quote for {self._miss_counts[pid]} consecutive "
                        f"checks. Venue says: {v.detail or 'no detail'}. The position's "
                        f"mark is incomplete until it answers - manual review required."
                    )
                else:
                    message = (
                        f"⚠ Position leg vanished: {v.position.symbol} - {scope} "
                        f"reported unknown by the venue for {self._miss_counts[pid]} "
                        f"consecutive checks (likely delisting). One-sided exposure "
                        f"risk - manual review / close required."
                    )
                await self._notifier.send(severity=Severity.ERROR, message=message)
        # Positions no longer reported as vanished have recovered or closed -
        # clear their debounce state and notify if we had alerted.
        for pid in list(self._miss_counts):
            if pid not in seen:
                del self._miss_counts[pid]
                symbol = self._alerted.pop(pid, None)
                if symbol is not None:
                    await self._notifier.send(
                        severity=Severity.INFO,
                        message=f"✓ Position legs OK again (or closed): {symbol}",
                    )

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Gate-state write loop


class GateStateLoop:
    """Calls WriteGateStateUseCase on a fixed cadence so the funding-API's /api/v1/bots/{mode}/gates
    endpoint sees fresh state. Writer-side errors are swallowed inside the use case - the loop never
    propagates them into the alerting path (this is observability, not a kill condition).
    """

    def __init__(
        self,
        *,
        use_case: WriteGateStateUseCase,
        notifier: Notifier,
        interval_sec: int = 60,
    ) -> None:
        self._uc = use_case
        self._loop = BackgroundLoop(
            name="gate_state",
            interval_sec=interval_sec,
            tick=self._uc.execute,
            notifier=notifier,
        )

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Bot heartbeat loop


class BotHeartbeatLoop:
    """Calls WriteBotHeartbeatUseCase on a short cadence so the funding-API's
    /api/v1/bots/{mode}/health endpoint can tell whether this bot is alive. Writer/halt errors are
    swallowed inside the use case - the loop never propagates them into the alerting path (liveness
    is observability, not a kill condition).
    """

    def __init__(
        self,
        *,
        use_case: WriteBotHeartbeatUseCase,
        notifier: Notifier,
        interval_sec: int = 30,
    ) -> None:
        self._uc = use_case
        self._loop = BackgroundLoop(
            name="bot_heartbeat",
            interval_sec=interval_sec,
            tick=self._uc.execute,
            notifier=notifier,
        )

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Daily PnL report loop


class DailyPnlReportLoop:
    """Sends today's realized PnL to the Notifier once per UTC day at ``hour_utc:00``."""

    def __init__(
        self,
        *,
        tracker: DailyPnLTracker,
        notifier: Notifier,
        clock: Clock,
        hour_utc: int = 23,
    ) -> None:
        if not 0 <= hour_utc < 24:
            raise ValueError(f"hour_utc must be in [0, 24), got {hour_utc}")
        self._tracker = tracker
        self._notifier = notifier
        self._clock = clock
        self._hour_utc = hour_utc
        self._running = True

    async def run(self) -> None:
        logger.info("loop_started", loop="daily_pnl_report", hour_utc=self._hour_utc)
        while self._running:
            wait = self._seconds_until_next_fire()
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                break
            # If `stop()` was called concurrently during the sleep above, the
            # next iteration's ``while self._running`` will catch it and exit
            # cleanly without firing.
            try:
                await self._fire()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("daily_pnl_report_failed")
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    break
        logger.info("loop_stopped", loop="daily_pnl_report")

    def stop(self) -> None:
        self._running = False

    def _seconds_until_next_fire(self) -> float:
        """Seconds from ``clock.now()`` to the next ``hour_utc:00`` boundary."""
        now = self._clock.now()
        today_fire = now.replace(hour=self._hour_utc, minute=0, second=0, microsecond=0)
        if now < today_fire:
            return (today_fire - now).total_seconds()
        return (today_fire + timedelta(days=1) - now).total_seconds()

    async def _fire(self) -> None:
        pnl = await self._tracker.pnl_today()
        amount = pnl.amount
        sign = "+" if amount >= 0 else "-"
        await self._notifier.send(
            severity=Severity.INFO,
            message=f"📊 Daily PnL: {sign}${abs(amount):,.2f}",
        )
        logger.info("daily_pnl_report_sent", pnl=str(amount))


class MakerKillSwitchLoop:
    """The monitor itself owns the decision and arming logic; this loop just drives it on a cadence. A
    bad cycle (transient DB error etc.) is swallowed by `BackgroundLoop` exception handling - the
    next cycle re-reads stats fresh, so transient errors don't accumulate.
    """

    def __init__(
        self,
        *,
        monitor: MakerKillSwitchMonitor,
        notifier: Notifier,
        interval_sec: int = 3600,
    ) -> None:
        self._monitor = monitor
        self._loop = BackgroundLoop(
            name="maker_kill_switch",
            interval_sec=interval_sec,
            tick=self._tick,
            notifier=notifier,
        )

    async def _tick(self) -> None:
        await self._monitor.evaluate_once()

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# A2: Fee-reconcile loop for open positions


class FeeReconcileLoop:
    """Periodically refreshes ``Order.fees_paid`` on OPEN positions."""

    def __init__(
        self,
        *,
        use_case: ReconcileOrderFeesUseCase,
        notifier: Notifier,
        interval_sec: int = 300,
        min_order_age_sec: int = 180,
        stranded_lookback_sec: int = 86_400,
    ) -> None:
        self._uc = use_case
        self._request = FeeReconcileRequest(
            min_order_age=_td(min_order_age_sec),
            stranded_lookback=_td(stranded_lookback_sec),
        )
        self._loop = BackgroundLoop(
            name="fee_reconcile",
            interval_sec=interval_sec,
            tick=self._tick,
            notifier=notifier,
        )

    async def _tick(self) -> None:
        await self._uc.execute(self._request)

    async def run(self) -> None:
        await self._loop.run()

    def stop(self) -> None:
        self._loop.stop()


# Helpers


def _td(seconds: int) -> timedelta:
    return timedelta(seconds=seconds)
