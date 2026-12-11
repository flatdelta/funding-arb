"""MirrorBot - the shadow runtime: one listener, one periodic sweep."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

import structlog

from bot.application.ports.funding_simulator import FundingSimulator
from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.mirror_lifecycle import MirrorEvent, MirrorLifecycle
from bot.infrastructure.shadow.live_feed import PsycopgLiveFeed


logger = structlog.get_logger("bot.shadow.runtime")


class MirrorBot:
    # The docker healthcheck reads this file (same contract as TradingBot): a
    # stale mtime marks the container unhealthy.
    _HEARTBEAT_PATH = Path("logs/.heartbeat")

    def __init__(
        self,
        *,
        feed: PsycopgLiveFeed,
        lifecycle: MirrorLifecycle,
        accrue: AccrueFundingUseCase,
        funding_simulator: FundingSimulator,
        accrual_interval_sec: float = 60.0,
        reconcile_interval_sec: float = 600.0,
        reconnect_backoff_sec: float = 5.0,
    ) -> None:
        self._feed = feed
        self._lifecycle = lifecycle
        self._accrue = accrue
        self._funding_simulator = funding_simulator
        self._accrual_interval = accrual_interval_sec
        self._reconcile_interval = reconcile_interval_sec
        self._backoff = reconnect_backoff_sec
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        await self._feed.connect()
        await self._lifecycle.reconcile()
        logger.info("mirror_bot_started")
        listen = asyncio.create_task(self._listen_forever(), name="mirror_listen")
        periodic = asyncio.create_task(self._periodic_forever(), name="mirror_periodic")
        try:
            await self._stop.wait()
        finally:
            listen.cancel()
            periodic.cancel()
            for task in (listen, periodic):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self._feed.close()
            logger.info("mirror_bot_stopped")

    # tasks

    async def _listen_forever(self) -> None:
        # Shutdown is cancellation (run() cancels both tasks); the flag check
        # is belt-and-braces, its False-exit unreachable by design.
        while not self._stop.is_set():  # pragma: no branch
            try:
                async for event in self._feed.events():
                    await self._lifecycle.handle_event(
                        MirrorEvent(
                            position_id=event.position_id,
                            event=event.event,
                            at=event.at,
                            received_at=event.received_at,
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("mirror_listen_broken", error=repr(exc)[:200])
                await asyncio.sleep(self._backoff)
                try:
                    await self._feed.connect()
                    await self._lifecycle.reconcile()
                except Exception as reconnect_exc:
                    logger.warning("mirror_reconnect_failed", error=repr(reconnect_exc)[:200])

    async def _periodic_forever(self) -> None:
        since_reconcile = 0.0
        while not self._stop.is_set():  # pragma: no branch - see _listen_forever
            await asyncio.sleep(self._accrual_interval)
            since_reconcile += self._accrual_interval
            with contextlib.suppress(OSError):  # missing logs/ dir must not kill the runtime
                self._HEARTBEAT_PATH.write_text(str(int(time.time())))
            try:
                await self._funding_simulator.tick()
                report = await self._accrue.execute()
                if report.accrued_count > 0:
                    logger.info(
                        "mirror_funding_accrued",
                        count=report.accrued_count,
                        total_usd=str(report.total_amount.amount),
                    )
            except Exception as exc:
                logger.warning("mirror_accrual_failed", error=repr(exc)[:200])
            if since_reconcile >= self._reconcile_interval:
                since_reconcile = 0.0
                try:
                    await self._lifecycle.reconcile()
                except Exception as exc:
                    logger.warning("mirror_reconcile_failed", error=repr(exc)[:200])
