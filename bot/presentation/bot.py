"""TradingBot - thin presentation shell."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

import structlog

from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.notifier import Notifier, Severity
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.tradability_checker import TradabilityChecker
from bot.application.services.bot_query import BotQueryService
from bot.application.services.tick_orchestrator import (
    TickOrchestrator,
    TickReport,
)
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.config.loader import AppSettings


logger = structlog.get_logger("bot.trading")


@runtime_checkable
class SupportsMaybeRefresh(Protocol):
    """Anything the bot loop can poll periodically - currently the symbol filter loaders. Tradability
    is also one but it pre-dates this protocol and is wired separately for back-compat.
    """

    async def maybe_refresh(self) -> None: ...


class TradingBot:
    _HEARTBEAT_PATH = Path("logs/.heartbeat")

    def __init__(
        self,
        *,
        settings: AppSettings,
        orchestrator: TickOrchestrator,
        positions: PositionRepository,
        notifier: Notifier,
        tradability: TradabilityChecker | None = None,
        filter_refreshers: Sequence[SupportsMaybeRefresh] | None = None,
        gateways: Mapping[Exchange, ExchangeGateway] | None = None,
        on_phase_timeout: Callable[[str], None] | None = None,
    ) -> None:
        self._settings = settings
        self._orchestrator = orchestrator
        self._positions = positions
        self._notifier = notifier
        self._tradability = tradability
        # List of additional things to call maybe_refresh() on each tick.
        # Currently the symbol-filter loaders so periodic re-fetches
        # auto-recover from "loaded bad data once at startup".
        self._filter_refreshers: tuple[SupportsMaybeRefresh, ...] = (
            tuple(filter_refreshers) if filter_refreshers else ()
        )
        # gateways are forwarded to BotQueryService for unrealized basis
        # computation in /status and /positions. Optional: when None, the query
        # service degrades to "n/a" basis fields (back-compat for tests and
        # minimal deployments).
        self._query = BotQueryService(
            positions=positions,
            settings=settings,
            gateways=gateways,
        )
        # Feeds the heartbeat's phase_timeouts telemetry so watchdog trips
        # reach /bots/{mode}/health instead of living only in the logs.
        self._on_phase_timeout = on_phase_timeout
        self._stop = orchestrator.stop
        self._started_at = datetime.now(UTC)
        self._total_opened = 0
        self._total_closed = 0
        self._consecutive_errors = 0

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._shutdown)

        s = self._settings
        logger.info(
            "bot_starting",
            dry_run=s.dry_run,
            max_positions=s.max_positions,
            position_size_usd=str(s.position_size_usd),
            scan_interval_sec=s.scan_interval_sec,
            dex=[str(d) for d in s.trading_dex],
            cex=[str(c) for c in s.trading_cex],
        )

        mode = {
            TradingMode.DRY_RUN: "DRY-RUN",
            TradingMode.TESTNET: "TESTNET",
            TradingMode.LIVE: "LIVE",
        }[s.trading_mode]
        await self._notifier.send(
            severity=Severity.INFO,
            message=(
                f"Bot started ({mode})\n"
                f"Max positions: {s.max_positions}\n"
                f"Size: ${s.position_size_usd}\n"
                f"Interval: {s.scan_interval_sec}s"
            ),
        )

        tick = 0
        while not self._stop.requested:
            tick += 1
            try:
                await self._stop.unless_requested(self._refresh_metadata())
                report = await self._orchestrator.execute(tick)
                await self._handle_report(report)
                self._consecutive_errors = 0
            except Exception:
                self._consecutive_errors += 1
                logger.exception("tick_failed", tick=tick, consecutive_errors=self._consecutive_errors)
                if self._consecutive_errors >= 3:
                    await self._notifier.send(
                        severity=Severity.ERROR,
                        message=f"3+ consecutive tick failures (tick {tick}). Check logs.",
                    )

            if not self._stop.requested:
                # Heartbeat for Docker healthcheck
                with contextlib.suppress(OSError):
                    self._HEARTBEAT_PATH.write_text(str(int(time.time())))
                await self._stop.sleep(self._settings.scan_interval_sec)

        await self._notifier.send(severity=Severity.WARNING, message="Bot stopped")
        logger.info("bot_stopped")

    async def _refresh_metadata(self) -> None:
        # Refresh tradability cache (no-op if <1h since last refresh)
        if self._tradability is not None and hasattr(self._tradability, "maybe_refresh"):
            await self._tradability.maybe_refresh()
        for refresher in self._filter_refreshers:
            try:
                await refresher.maybe_refresh()
            except Exception as exc:
                logger.warning(
                    "filter_refresh_failed",
                    refresher=type(refresher).__name__,
                    error=repr(exc)[:200],
                )

    async def _handle_report(self, report: TickReport) -> None:
        """Log and notify based on tick results."""
        for opened in report.opened:
            self._total_opened += 1
            logger.info(
                "position_opened",
                symbol=str(opened.symbol),
                score=f"{opened.score:.3f}",
                apr=f"{opened.apr:.0f}%",
                pair=opened.pair_desc,
                long_slippage_pct=f"{opened.long_slippage_pct:+.4f}",
                short_slippage_pct=f"{opened.short_slippage_pct:+.4f}",
                slippage_pnl_usd=f"{opened.slippage_pnl_usd:+.4f}",
            )
            await self._notifier.send(
                severity=Severity.INFO,
                message=(
                    f"OPENED {opened.symbol}\n"
                    f"Score: {opened.score:.3f}\n"
                    f"APR: {opened.apr:.0f}%\n"
                    f"Pair: {opened.pair_desc}\n"
                    f"Slip: long {opened.long_slippage_pct:+.3f}% / "
                    f"short {opened.short_slippage_pct:+.3f}% "
                    # PnL convention: + = better fills than reference (kept
                    # money), - = lost to slippage. Same sign as Basis/Fund/NET
                    # on /positions.
                    f"(${opened.slippage_pnl_usd:+.2f})\n"
                    f"Holding: {report.holding}/{report.max_positions}"
                ),
            )

        for closed in report.closed:
            self._total_closed += 1
            logger.info(
                "position_closed",
                symbol=str(closed.symbol),
                reason=closed.reason,
                basis=str(closed.basis_pnl),
                pnl=str(closed.net_pnl.amount),
                funding=str(closed.funding),
                fees=str(closed.fees),
            )
            # Breakdown laid out so the operator can eyeball the invariant
            await self._notifier.send(
                severity=Severity.INFO if closed.net_pnl.amount >= 0 else Severity.WARNING,
                message=(
                    f"CLOSED {closed.symbol}\n"
                    f"Reason: {closed.reason}\n"
                    f"Basis: ${closed.basis_pnl:+.2f} | "
                    f"Fund: ${closed.funding:+.2f} | "
                    f"Fees: $-{closed.fees:.2f}\n"
                    f"NET:   ${closed.net_pnl.amount:+.2f}\n"
                    f"Holding: {report.holding}/{report.max_positions}"
                ),
            )

        if report.accrued_count > 0:
            logger.info("funding_accrued", count=report.accrued_count, total_usd=str(report.accrued_total))

        for err in report.errors:
            if err.is_timeout:
                logger.error("phase_timeout", phase=err.phase, detail=err.error)
                if self._on_phase_timeout is not None:
                    self._on_phase_timeout(str(err.phase))
                await self._notifier.send(severity=Severity.WARNING, message=f"{err.phase} timed out: {err.error}")
            else:
                logger.error("phase_failed", phase=err.phase, error=err.error)

        logger.info(
            "tick_done",
            tick=report.tick,
            opened=report.opened_count,
            closed=report.closed_count,
            holding=report.holding,
            slots_free=report.slots_free,
            ranked=report.scan_ranked,
            filtered=report.scan_filtered,
        )

        # Liquidation events - critical notifications
        for liq in report.liquidations:
            logger.error(
                "position_liquidated",
                symbol=liq.symbol,
                leg=liq.liquidated_leg,
                margin_lost=f"${liq.margin_lost:.2f}",
                surviving_pnl=f"${liq.surviving_leg_pnl:.2f}",
                funding=f"${liq.funding:.2f}",
            )
            await self._notifier.send(
                severity=Severity.ERROR,
                message=(
                    f"LIQUIDATED {liq.symbol}\n"
                    f"Leg: {liq.liquidated_leg} margin exhausted\n"
                    f"Margin lost: ${liq.margin_lost:.2f}\n"
                    f"Surviving leg PnL: ${liq.surviving_leg_pnl:+.2f}\n"
                    f"Funding: ${liq.funding:+.2f}\n"
                    f"Position auto-closed"
                ),
            )

        # Margin alerts - urgent notifications
        for alert in report.margin_alerts:
            logger.warning(
                "margin_alert",
                symbol=alert.symbol,
                exchange=alert.exchange,
                leg=alert.leg_side,
                margin_ratio=f"{alert.margin_ratio:.1%}",
                unrealized_loss=f"${alert.unrealized_loss:.2f}",
                liq_price=f"${alert.liquidation_price:.6f}",
            )
            await self._notifier.send(
                severity=Severity.ERROR,
                message=(
                    f"MARGIN WARNING {alert.symbol}\n"
                    f"Leg: {alert.leg_side} on {alert.exchange}\n"
                    f"Margin: {alert.margin_ratio:.1%} remaining\n"
                    f"Loss: ${alert.unrealized_loss:.2f} / ${alert.initial_margin:.2f}\n"
                    f"Entry: ${alert.entry_price:.6f} -> Now: ${alert.current_price:.6f}\n"
                    f"Liq price: ${alert.liquidation_price:.6f}\n"
                    f"ACTION: Transfer margin to {alert.exchange}"
                ),
            )

    # Telegram command handlers

    async def handle_status(self) -> str:
        return await self._query.status_summary(
            started_at=self._started_at,
            total_opened=self._total_opened,
            total_closed=self._total_closed,
            consecutive_errors=self._consecutive_errors,
        )

    async def handle_positions(self) -> str:
        return await self._query.positions_detail()

    async def handle_scan(self) -> str:
        return "Scan runs automatically each tick. Use /status for current state."

    async def handle_pause(self) -> str:
        self._stop.request()
        return "Bot paused. Restart container to resume."

    def _shutdown(self) -> None:
        logger.info("shutdown_signal")
        self._stop.request()
