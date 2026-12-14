"""Daemon lifecycle: startup, tick loop, graceful shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Coroutine, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from data_daemon.application.rate_budget import RateBudgetBoard
from data_daemon.application.tick_scheduler import TickScheduler


# What the daemon reports when no collection phase is running.
IDLE_PHASE = "idle"

# How long a cancelled phase gets to unwind once a stop was requested. The work
# is network I/O that ends at its next await; this only bounds a coroutine that
# swallows the cancellation.
STOP_GRACE_SEC = 5.0

# How long a phase may run before the heartbeat reports it as an overrun.
#
# An overrun is COUNTED, never cancelled.
PHASE_BUDGET_SEC: dict[str, float] = {
    "funding": 300.0,
    "prices": 600.0,
    "liquidity": 900.0,
    "latest_prices": 120.0,
}
DEFAULT_PHASE_BUDGET_SEC = 600.0


if TYPE_CHECKING:
    from data_daemon.application.collect_funding import CollectFundingRatesHandler
    from data_daemon.application.collect_latest_prices import CollectLatestPricesHandler
    from data_daemon.application.collect_liquidity import CollectLiquidityHandler
    from data_daemon.application.collect_prices import CollectPricesHandler
    from data_daemon.application.error_counters import ErrorCounters
    from data_daemon.application.settings import DaemonSettings
    from data_daemon.domain.ports import ExchangeConnection, HeartbeatWriter

log = structlog.get_logger()


class DaemonService:
    def __init__(
        self,
        settings: DaemonSettings,
        connections: list[ExchangeConnection],
        heartbeat_writer: HeartbeatWriter,
        funding_handler: CollectFundingRatesHandler,
        prices_handler: CollectPricesHandler,
        liquidity_handler: CollectLiquidityHandler,
        error_counters: ErrorCounters | None = None,
        rate_budget: RateBudgetBoard | None = None,
        latest_prices_handler: CollectLatestPricesHandler | None = None,
    ) -> None:
        self._settings = settings
        self._connections = connections
        self._heartbeat = heartbeat_writer
        self._funding = funding_handler
        self._prices = prices_handler
        self._liquidity = liquidity_handler
        self._latest_prices = latest_prices_handler
        self._error_counters = error_counters
        self._rate_budget = rate_budget

        self._scheduler = TickScheduler(settings.funding_collect_interval_min)
        self._stop_event = asyncio.Event()
        self._tick_count = 0
        self._phase = IDLE_PHASE
        self._phase_started: datetime | None = None
        self._phase_counted = False
        self._phase_overruns = 0
        self._last_overrun_phase: str | None = None
        self._last_overrun_ts: str | None = None

    # public

    async def run(self) -> None:
        log.info(
            "daemon_starting",
            cex=list(self._settings.cex_exchanges),
            dex=list(self._settings.dex_exchanges),
            check_interval=self._settings.check_interval_sec,
        )

        # Before connecting: a stop request during startup has to be heard too.
        self._install_signal_handlers()

        if not await self._unless_stopped(self._connect_all()):
            await self._shutdown()
            return

        # Liveness is written from here, not from the end of a tick, so a phase
        # that runs for minutes stops reading as a dead process . This task
        # only touches the heartbeat file, so it keeps answering while a
        # collection phase awaits its venues - and stops the moment the event
        # loop itself does, which is the wedge the liveness alert is actually
        # for.
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="daemon_heartbeat")
        try:
            # Immediate first tick, then one per interval until a stop is requested.
            running = await self._unless_stopped(self._tick())
            while running:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._settings.check_interval_sec,
                    )
                    break  # stop_event set
                except TimeoutError:
                    running = await self._unless_stopped(self._tick())
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task

        await self._shutdown()

    async def _unless_stopped(self, work: Coroutine[Any, Any, None]) -> bool:
        """Run ``work`` to its end unless a stop is requested first."""
        task = asyncio.ensure_future(work)
        stop = asyncio.ensure_future(self._stop_event.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                task.result()  # a failure in the work surfaces here, as before
                return True
            log.info("daemon_stop_requested", phase=self._phase)
            return False
        finally:
            stop.cancel()
            if not task.done():
                task.cancel()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True),
                        timeout=STOP_GRACE_SEC,
                    )

    def request_stop(self) -> None:
        """Signal-safe: can be called multiple times."""
        self._stop_event.set()

    # private

    async def _connect_all(self) -> None:
        for conn in self._connections:
            try:
                await conn.connect()
            except Exception as exc:
                log.error(
                    "connection_failed",
                    connection=type(conn).__name__,
                    error=str(exc),
                )

    async def _tick(self) -> None:
        bound_log = log.bind(tick=self._tick_count)

        if self._scheduler.should_collect_funding():
            try:
                with self._phase_scope("funding"):
                    await self._funding.execute()
                self._scheduler.mark_funding_collected()
            except Exception as exc:
                bound_log.error("funding_tick_error", error=str(exc), exc_info=True)

        if self._scheduler.should_collect_prices():
            try:
                with self._phase_scope("prices"):
                    await self._prices.execute()
            except Exception as exc:
                bound_log.error("prices_tick_error", error=str(exc), exc_info=True)

            try:
                with self._phase_scope("liquidity"):
                    await self._liquidity.execute()
            except Exception as exc:
                bound_log.error("liquidity_tick_error", error=str(exc), exc_info=True)

            self._scheduler.mark_prices_collected()

        interval = self._settings.latest_prices_interval_sec
        if self._latest_prices is not None and interval > 0 and self._scheduler.should_collect_latest_prices(interval):
            try:
                with self._phase_scope("latest_prices"):
                    await self._latest_prices.execute()
            except Exception as exc:  # pragma: no cover - handler already isolates per-source errors
                bound_log.error("latest_prices_tick_error", error=str(exc), exc_info=True)
            self._scheduler.mark_latest_prices_collected()

        self._tick_count += 1
        self._write_heartbeat()

    # phases

    @contextlib.contextmanager
    def _phase_scope(self, name: str) -> Iterator[None]:
        """Mark ``name`` as the phase now running, for the heartbeat."""
        self._phase = name
        self._phase_started = datetime.now(UTC)
        self._phase_counted = False
        try:
            yield
        finally:
            self._phase = IDLE_PHASE
            self._phase_started = None
            self._phase_counted = False

    def _note_overrun(self) -> None:
        """Count the running phase once if it has outrun its budget."""
        started = self._phase_started
        if started is None or self._phase_counted:
            return
        budget = PHASE_BUDGET_SEC.get(self._phase, DEFAULT_PHASE_BUDGET_SEC)
        elapsed = (datetime.now(UTC) - started).total_seconds()
        if elapsed < budget:
            return
        self._phase_counted = True
        self._phase_overruns += 1
        self._last_overrun_phase = self._phase
        self._last_overrun_ts = datetime.now(UTC).isoformat()
        log.warning(
            "daemon_phase_overrun",
            phase=self._phase,
            elapsed_sec=round(elapsed, 1),
            budget_sec=budget,
        )

    async def _heartbeat_loop(self) -> None:
        """Write liveness on a fixed interval for as long as the loop runs."""
        while not self._stop_event.is_set():
            self._note_overrun()
            self._write_heartbeat()
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.heartbeat_interval_sec,
                )
                return  # stop_event set
            except TimeoutError:
                continue

    def _write_heartbeat(self) -> None:
        from data_daemon.domain.models import Heartbeat

        if self._error_counters is None:
            errors = None
            errors_by_window = None
        else:
            errors = self._error_counters.snapshot()
            errors_by_window = self._error_counters.snapshot_all_windows()
        hb = Heartbeat(
            ts=datetime.now(UTC).isoformat(),
            tick=self._tick_count,
            cex=list(self._settings.cex_exchanges),
            dex=list(self._settings.dex_exchanges),
            errors_last_hour=errors,
            errors_by_window=errors_by_window,
            rate_budget=self._rate_budget.snapshot() if self._rate_budget else None,
            phase=self._phase,
            phase_started_at=(self._phase_started.isoformat() if self._phase_started else None),
            phase_overruns=self._phase_overruns,
            last_overrun_phase=self._last_overrun_phase,
            last_overrun_ts=self._last_overrun_ts,
        )
        try:
            self._heartbeat.write(hb)
        except Exception as exc:
            log.warning("heartbeat_write_failed", error=str(exc))

    async def _shutdown(self) -> None:
        log.info("daemon_shutdown_start")
        # Persist watchlist
        try:
            self._liquidity.persist_watchlist()
        except Exception as exc:
            log.warning("watchlist_persist_error", error=str(exc))

        # Close all connections
        for conn in self._connections:
            try:
                await conn.close()
            except Exception as exc:
                log.warning(
                    "connection_close_error",
                    connection=type(conn).__name__,
                    error=str(exc),
                )
        log.info("daemon_stopped")

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.request_stop)
