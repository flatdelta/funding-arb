"""CLI entry point: `python -m bot <command>`."""

import asyncio
import contextlib
import logging
import os
import sys
from typing import TYPE_CHECKING, Any, cast

import click
import structlog

from bot.application.ports import Notifier
from bot.infrastructure.logging import setup_logging


if TYPE_CHECKING:
    from dishka import AsyncContainer

    from bot.application.settings import AppSettings as MirrorSettings


@click.group()
def cli() -> None:
    """DEX-CEX funding rate arbitrage bot."""


@cli.command()
@click.argument("config_path", default="config.json")
def run(config_path: str) -> None:
    """Start the trading bot."""
    asyncio.run(_run(config_path))
    # A clean stop: the loops, the gateways and the database are closed. What
    # is left is the interpreter freeing the rate tape object by object, and
    # with 6 GB of it that took 47 s.
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


async def _run(config_path: str) -> None:
    from bot.application.ports.position_repository import PositionRepository
    from bot.application.services.tick_orchestrator import TickOrchestrator
    from bot.application.use_cases.reconcile_startup import StartupReconciler
    from bot.di.container import make_container
    from bot.infrastructure.config.loader import AppSettings, load_config
    from bot.presentation.bot import TradingBot

    raw_config = load_config(config_path)
    log_dir = str(__import__("pathlib").Path(raw_config.get("log_file", "logs/bot.log")).parent)
    setup_logging(level="INFO", log_dir=log_dir)

    logger = structlog.get_logger()
    # Baked in at image build (deployment/Dockerfile ARG).
    git_revision = os.environ.get("GIT_REVISION") or "unknown"
    if git_revision == "unknown":
        logger.warning("git_revision_unstamped", config=config_path)
    logger.info("starting", config=config_path, git_revision=git_revision)

    container = make_container(raw_config)
    _closeables: list = []  # track resources for shutdown

    # Shadow-bot composition switch
    settings_early = await container.get(AppSettings)
    if settings_early.mirror_live_dsn:
        try:
            await _run_mirror(container, settings_early)
        finally:
            await container.close()
        return

    try:
        # Startup reconciliation
        reconciler = await container.get(StartupReconciler)
        report = await reconciler.reconcile()
        if not report.all_matched and report.matches:
            logger.error(
                "reconciliation_failed",
                orphan=report.orphan_count,
                ghost=report.ghost_count,
            )
            settings_pre = await container.get(AppSettings)
            if not settings_pre.dry_run:
                raise SystemExit(
                    f"Startup reconciliation failed: "
                    f"{report.orphan_count} orphan, {report.ghost_count} ghost. "
                    f"Manual review required."
                )
            logger.warning("reconciliation_mismatch_in_dry_run_continuing")

        settings = await container.get(AppSettings)

        # Single source of truth for "what exchanges are we trading on"
        all_exchanges = list(settings.trading_dex) + list(settings.trading_cex)

        # Load tradability data

        from bot.application.ports.tradability_checker import TradabilityChecker

        tradability = await container.get(TradabilityChecker)
        _closeables.append(tradability)

        if hasattr(tradability, "load"):
            from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour
            from bot.infrastructure.exchanges.profiles import try_profile_for

            for exch in all_exchanges:
                profile = try_profile_for(exch)
                if profile is None:
                    continue
                client = cast("BaseExchangeBehaviour", profile).make_metadata_client()
                if client is None:
                    continue
                await tradability.load(exch, client)

        # Track gateways for shutdown
        from bot.di.types import GatewayRegistry

        registry = await container.get(GatewayRegistry)
        _closeables.extend(registry.values())

        # Preload markets
        for exch in all_exchanges:
            gw = registry.get(exch)
            if gw is None:
                continue
            try:
                await gw.preload_markets()
                logger.info("markets_preloaded", exchange=str(exch))
            except Exception as exc:
                # Non-fatal - first real call will retry the load. Don't block
                # startup; a slow network blip shouldn't prevent the bot from
                # coming up.
                logger.warning(
                    "markets_preload_failed",
                    exchange=str(exch),
                    exc_type=type(exc).__name__,
                    error=repr(exc)[:200],
                )

        # Load per-symbol trading filters
        # Populates SymbolFiltersProvider via SymbolFiltersBootstrap, which
        # owns the loader instances + CCXT-client lifecycle for periodic
        # refresh.
        from bot.infrastructure.market_data.symbol_filters_bootstrap import (
            SymbolFiltersBootstrap,
        )

        filters_bootstrap = await container.get(SymbolFiltersBootstrap)
        await filters_bootstrap.bootstrap()
        # Bootstrap owns the CCXT clients used for filter loading; registering
        # for shutdown ensures they close cleanly. The bootstrap's close() also
        # tolerates being called when no clients were retained (Aster-only
        # deployments, dry-run).
        _closeables.append(filters_bootstrap)

        # Heartbeat use case is needed before TradingBot: the bot feeds
        # phase-timeout telemetry into it, the loop below writes it out.
        from bot.application.use_cases.write_bot_heartbeat import WriteBotHeartbeatUseCase

        heartbeat_uc = await container.get(WriteBotHeartbeatUseCase)

        orchestrator = await container.get(TickOrchestrator)
        bot = TradingBot(
            settings=settings,
            orchestrator=orchestrator,
            positions=await container.get(PositionRepository),
            notifier=await container.get(Notifier),
            tradability=tradability,
            # TradingBot calls maybe_refresh() on each tick. Loaders are
            # self-rate-limiting (default 1h interval), so this is a cheap
            # no-op except once per hour.
            filter_refreshers=filters_bootstrap.refreshers,
            # gateways forwarded to BotQueryService so /status and /positions
            # can compute unrealized basis from live quotes. The same registry
            # that the trading path uses -- one source, no second wiring.
            gateways=registry,
            # Watchdog trips land in the heartbeat -> /bots/{mode}/health, not
            # just the logs (operator-invisible before).
            on_phase_timeout=heartbeat_uc.record_phase_timeout,
        )

        # Background loops: reconcile + margin monitor
        from bot.application.ports.clock import Clock
        from bot.application.ports.halt_switch import HaltSwitch
        from bot.application.services.background_loops import (
            BotHeartbeatLoop,
            DailyPnlReportLoop,
            FeeReconcileLoop,
            GateStateLoop,
            MakerKillSwitchLoop,
            MarginMonitorLoop,
            PositionLegMonitorLoop,
            ReconcileLoop,
        )
        from bot.application.services.maker_kill_switch import MakerKillSwitchMonitor
        from bot.application.use_cases.daily_pnl import DailyPnLTracker
        from bot.application.use_cases.kill_switch import KillSwitchUseCase
        from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
        from bot.application.use_cases.reconcile_order_fees import ReconcileOrderFeesUseCase
        from bot.application.use_cases.reconcile_orders import ReconcileOrdersUseCase
        from bot.application.use_cases.write_gate_state import WriteGateStateUseCase

        reconcile_uc = await container.get(ReconcileOrdersUseCase)
        margin_uc = await container.get(MarginMonitorUseCase)
        notifier = await container.get(Notifier)
        gate_state_uc = await container.get(WriteGateStateUseCase)

        reconcile_loop = ReconcileLoop(
            use_case=reconcile_uc,
            notifier=notifier,
            interval_sec=settings.reconcile_interval_sec,
            grace_period_sec=settings.reconcile_grace_period_sec,
            not_found_grace_sec=settings.reconcile_not_found_grace_sec,
        )
        margin_loop = MarginMonitorLoop(
            use_case=margin_uc,
            notifier=notifier,
            clock=await container.get(Clock),
            interval_sec=60,
        )
        gate_state_loop = GateStateLoop(
            use_case=gate_state_uc,
            notifier=notifier,
            interval_sec=settings.gate_state_write_interval_sec,
        )
        heartbeat_loop = BotHeartbeatLoop(
            use_case=heartbeat_uc,
            notifier=notifier,
            interval_sec=settings.bot_heartbeat_write_interval_sec,
        )
        # The warm-up blocks the event loop while it reads the tape. A loop that
        # opened a database connection just before that lost it to the connect
        # timeout, so only the heartbeat, which needs no database, starts first.
        heartbeat_task = asyncio.create_task(heartbeat_loop.run(), name="bot_heartbeat_loop")
        await orchestrator.warm_up()
        reconcile_task = asyncio.create_task(reconcile_loop.run(), name="reconcile_loop")
        margin_task = asyncio.create_task(margin_loop.run(), name="margin_loop")
        gate_state_task = asyncio.create_task(gate_state_loop.run(), name="gate_state_loop")

        # Daily PnL report - only when both Telegram and the cron are enabled.
        # The notifier port is whatever DI wired (LogNotifier in dry-run,
        # TelegramNotifier when telegram is configured), so the loop is
        # harmless if Telegram is off; gating on the flag lets operators turn
        # off the digest without disabling Telegram alerts.
        daily_pnl_task = None
        if settings.telegram.enabled and settings.daily_pnl_report_enabled:
            tracker = await container.get(DailyPnLTracker)
            clock = await container.get(Clock)
            daily_pnl_loop = DailyPnlReportLoop(
                tracker=tracker,
                notifier=notifier,
                clock=clock,
                hour_utc=settings.daily_pnl_report_hour_utc,
            )
            daily_pnl_task = asyncio.create_task(daily_pnl_loop.run(), name="daily_pnl_report_loop")

        maker_kill_switch_task = None
        if settings.maker_kill_switch_enabled:
            maker_monitor = await container.get(MakerKillSwitchMonitor)
            maker_kill_switch_loop = MakerKillSwitchLoop(
                monitor=maker_monitor,
                notifier=notifier,
                interval_sec=settings.maker_kill_switch_interval_sec,
            )
            maker_kill_switch_task = asyncio.create_task(
                maker_kill_switch_loop.run(),
                name="maker_kill_switch_loop",
            )

        # A2: Fee-reconcile loop - periodically refresh entry fees on OPEN
        # positions whose place_order inline-response returned fees=0.
        # Defaults: 5 min cadence, 3 min min-age.
        fee_reconcile_task = None
        if settings.fee_reconcile_enabled:
            fee_reconcile_uc = await container.get(ReconcileOrderFeesUseCase)
            fee_reconcile_loop = FeeReconcileLoop(
                use_case=fee_reconcile_uc,
                notifier=notifier,
                interval_sec=settings.fee_reconcile_interval_sec,
                min_order_age_sec=settings.fee_reconcile_min_age_sec,
                stranded_lookback_sec=settings.fee_reconcile_stranded_lookback_sec,
            )
            fee_reconcile_task = asyncio.create_task(
                fee_reconcile_loop.run(),
                name="fee_reconcile_loop",
            )
        # Runtime delisting / vanished-leg monitor. Detection + alert only
        # (never auto-closes).
        leg_monitor_task = None
        if settings.leg_monitor_enabled:
            from bot.application.use_cases.monitor_position_legs import (
                MonitorPositionLegsUseCase,
            )

            leg_monitor_uc = await container.get(MonitorPositionLegsUseCase)
            leg_monitor_loop = PositionLegMonitorLoop(
                use_case=leg_monitor_uc,
                notifier=notifier,
                interval_sec=settings.leg_monitor_interval_sec,
                consecutive_misses=settings.leg_monitor_consecutive_misses,
                unquotable_misses=settings.leg_monitor_unquotable_misses,
            )
            leg_monitor_task = asyncio.create_task(
                leg_monitor_loop.run(),
                name="position_leg_monitor_loop",
            )
        logger.info("background_loops_started")

        tg_task = None
        if settings.telegram.enabled:
            from bot.presentation.telegram_commands import TelegramCommandHandler

            halt_switch = await container.get(HaltSwitch)
            kill_switch = await container.get(KillSwitchUseCase)
            trading_exchanges = list(settings.trading_dex) + list(settings.trading_cex)

            tg_handler = TelegramCommandHandler(
                bot_token=settings.telegram.bot_token,
                chat_id=settings.telegram.chat_id,
                trading_bot=bot,
                halt_switch=halt_switch,
                kill_switch=kill_switch,
                kill_switch_exchanges=trading_exchanges,
            )
            tg_task = asyncio.create_task(tg_handler.run())
            logger.info("telegram_commands_enabled")

        try:
            heartbeat_uc.mark_running()
            await bot.run()
            heartbeat_uc.mark_stopped()
        except asyncio.CancelledError, KeyboardInterrupt:
            # Graceful shutdown (SIGTERM from `docker stop`, or Ctrl-C).
            heartbeat_uc.mark_stopped("shutdown_signal")
            raise
        except Exception as exc:
            heartbeat_uc.mark_error(f"{type(exc).__name__}: {str(exc)[:200]}")
            raise
        finally:
            reconcile_loop.stop()
            margin_loop.stop()
            gate_state_loop.stop()
            heartbeat_loop.stop()
            for task in (reconcile_task, margin_task, gate_state_task, heartbeat_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # Terminal heartbeat flush: loop is stopped, so write the final
            # stopped/error state once. Lets the dashboard tell a clean stop
            # from a crash (a crash simply lets the last `running` heartbeat go
            # stale -> the API reports state "unknown").
            with contextlib.suppress(Exception):
                await heartbeat_uc.execute()
            if daily_pnl_task is not None:
                daily_pnl_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await daily_pnl_task
            if maker_kill_switch_task is not None:
                maker_kill_switch_loop.stop()
                maker_kill_switch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await maker_kill_switch_task
            if fee_reconcile_task is not None:
                fee_reconcile_loop.stop()
                fee_reconcile_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await fee_reconcile_task
            if leg_monitor_task is not None:
                leg_monitor_loop.stop()
                leg_monitor_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await leg_monitor_task
            if tg_task is not None:
                tg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tg_task
    finally:
        # Together, not in turn: a ccxt client sleeps 0.25 s in its close(),
        # and there are about 45 of them.
        async def _close(resource: Any) -> None:
            try:
                await resource.close()
                logger.debug("resource_closed", resource=type(resource).__name__)
            except Exception as exc:
                logger.warning("resource_close_failed", resource=type(resource).__name__, error=repr(exc))

        await asyncio.gather(*(_close(r) for r in _closeables if hasattr(r, "close")))

        await container.close()
        logger.info("container_closed")


async def _run_mirror(container: AsyncContainer, settings: MirrorSettings) -> None:
    """The shadow runtime: mirror live trades, decide nothing."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from bot.application.ports.clock import Clock
    from bot.application.ports.executor import ExecutorPort
    from bot.application.ports.funding_simulator import FundingSimulator
    from bot.application.ports.notifier import Notifier
    from bot.application.services.background_loops import BotHeartbeatLoop
    from bot.application.trading_mode import TradingMode
    from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
    from bot.application.use_cases.mirror_lifecycle import MirrorLifecycle
    from bot.application.use_cases.write_bot_heartbeat import WriteBotHeartbeatUseCase
    from bot.di.types import UowFactory
    from bot.infrastructure.shadow.comparison_recorder import SqlComparisonRecorder
    from bot.infrastructure.shadow.live_feed import PsycopgLiveFeed
    from bot.infrastructure.shadow.sim_execution import SimMirrorExecution
    from bot.presentation.mirror_bot import MirrorBot

    logger = structlog.get_logger()
    if settings.trading_mode is not TradingMode.DRY_RUN:
        raise SystemExit("mirror mode requires trading_mode=dry_run - the mirror must be physically unable to trade")
    assert settings.mirror_live_dsn is not None  # the branch condition; narrows for mypy

    feed = PsycopgLiveFeed(settings.mirror_live_dsn)
    execution = SimMirrorExecution(
        executor=await container.get(ExecutorPort),
        uow_factory=await container.get(UowFactory),
        clock=await container.get(Clock),
    )
    recorder = SqlComparisonRecorder(await container.get(async_sessionmaker[AsyncSession]))
    lifecycle = MirrorLifecycle(feed=feed, execution=execution, recorder=recorder)
    bot = MirrorBot(
        feed=feed,
        lifecycle=lifecycle,
        accrue=await container.get(AccrueFundingUseCase),
        funding_simulator=await container.get(FundingSimulator),
    )

    heartbeat_uc = await container.get(WriteBotHeartbeatUseCase)
    heartbeat_loop = BotHeartbeatLoop(
        use_case=heartbeat_uc,
        notifier=await container.get(Notifier),
    )
    heartbeat_uc.mark_running()
    heartbeat_task = asyncio.create_task(heartbeat_loop.run(), name="mirror_heartbeat")

    logger.info("mirror_mode_starting", live_dsn_host=settings.mirror_live_dsn.split("@")[-1])
    try:
        await bot.run()
    except asyncio.CancelledError, KeyboardInterrupt:
        logger.info("mirror_shutdown_signal")
        heartbeat_uc.mark_stopped("shutdown_signal")
    finally:
        bot.stop()
        heartbeat_loop.stop()
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await heartbeat_uc.execute()  # terminal flush
        logger.info("mirror_stopped")


@cli.command()
@click.argument("state_json", default="data_ccxt/legacy_state.json")
def migrate(state_json: str) -> None:
    """Migrate open positions from legacy_state.json -> SQLite."""
    setup_logging(level="INFO", log_dir="logs")

    from bot.scripts.migrate_state import migrate as do_migrate

    db_url = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://funding_bot:funding_bot@localhost:5432/funding_bot",  # pragma: allowlist secret
    )
    asyncio.run(do_migrate(state_json, db_url))


@cli.command()
def schema() -> None:
    """Create/upgrade DB schema via Alembic."""
    import subprocess

    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
    )
    click.echo(result.stdout)
    if result.returncode != 0:
        click.echo(result.stderr, err=True)
        raise SystemExit(result.returncode)
    click.echo("Schema up to date.")


if __name__ == "__main__":
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    cli()
