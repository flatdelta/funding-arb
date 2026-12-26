"""UseCasesProvider - all five application use cases."""

import os
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

import structlog
from dishka import Provider, Scope, provide

from bot.application.ports.basis_range_reader import BasisRangeReader
from bot.application.ports.bot_heartbeat_writer import BotHeartbeatWriter
from bot.application.ports.clock import Clock
from bot.application.ports.entry_rejection_recorder import EntryRejectionRecorder
from bot.application.ports.entry_scan_writer import EntryScanWriter
from bot.application.ports.event_bus import EventBus
from bot.application.ports.executor import ExecutorPort
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.funding_ledger import FundingLedger
from bot.application.ports.funding_simulator import FundingSimulator
from bot.application.ports.funding_submitter import FundingSubmitter
from bot.application.ports.gate_state_writer import GateStateWriter
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.ports.liquidity_checker import LiquidityChecker
from bot.application.ports.market_stability import MarketStabilityChecker
from bot.application.ports.notifier import Notifier
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.ports.tradability_checker import TradabilityChecker
from bot.application.ports.volatility_checker import VolatilityChecker
from bot.application.ports.watermark_store import InversionWatermarkStore
from bot.application.services.close_failure_tracker import CloseFailureTracker
from bot.application.services.maker_execution_policy import MakerConfig
from bot.application.services.maker_kill_switch import (
    MakerKillSwitchConfig,
    MakerKillSwitchMonitor,
)
from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.application.trading_mode import TradingMode
from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import ClosePositionUseCase
from bot.application.use_cases.daily_pnl import DailyPnLTracker
from bot.application.use_cases.evaluate_exits import (
    EvaluateExitsUseCase,
)
from bot.application.use_cases.kill_switch import KillSwitchUseCase
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.application.use_cases.monitor_position_legs import MonitorPositionLegsUseCase
from bot.application.use_cases.open_position import OpenPositionUseCase
from bot.application.use_cases.reconcile_order_fees import ReconcileOrderFeesUseCase
from bot.application.use_cases.reconcile_orders import ReconcileOrdersUseCase
from bot.application.use_cases.reconcile_startup import (
    ExchangePositionChecker,
    StartupReconciler,
)
from bot.application.use_cases.scan_opportunities import ScanOpportunitiesUseCase
from bot.application.use_cases.write_bot_heartbeat import WriteBotHeartbeatUseCase
from bot.application.use_cases.write_gate_state import WriteGateStateUseCase
from bot.di.providers.exchanges import SimulatedCapitalHolder
from bot.di.types import EntryPriceCaps, GatewayRegistry, UowFactory
from bot.domain.services import FilterConfig
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.entry_validator import EntryValidator
from bot.domain.services.exit_policy import ExitPolicy
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.position_sizer import PositionSizer
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.config.loader import AppSettings
from bot.infrastructure.exchanges.profiles import all_profiles
from bot.infrastructure.execution.dry_run_executor import DryRunExecutor
from bot.infrastructure.execution.live_executor import LiveExecutor
from bot.infrastructure.safety.file_halt_switch import MakerHaltSwitch
from shared.json_contracts import entry_scan_path


_HalfSpreadBpsMap = Mapping[Exchange, Decimal]


def _stamped_version() -> str | None:
    """The commit this image was built from, or None when unstamped."""
    version = os.environ.get("BOT_VERSION") or os.environ.get("GIT_REVISION")
    return None if version in (None, "", "unknown") else version


logger = structlog.get_logger()


class UseCasesProvider(Provider):
    """APP-scoped use cases. UoW is created per-invocation via factory."""

    scope = Scope.APP

    @provide
    def maker_config(self, settings: AppSettings) -> MakerConfig:
        return MakerConfig(
            enabled=settings.maker_execution_enabled,
            fallback_to_market=settings.maker_fallback_to_market,
            hedge_sync_strict=settings.maker_hedge_sync_strict,
            hedge_sync_extra_timeout_sec=settings.maker_hedge_sync_extra_timeout_sec,
        )

    @provide
    def executor(
        self,
        settings: AppSettings,
        gateways: GatewayRegistry,
        clock: Clock,
    ) -> ExecutorPort:
        if settings.trading_mode is TradingMode.DRY_RUN:
            return DryRunExecutor(
                quote_sources=dict(gateways),
                clock=clock,
            )
        return LiveExecutor(  # pragma: no cover - live-mode DI; tested via integration
            gateways=dict(gateways),
            clock=clock,
        )

    @provide
    def maker_kill_switch_config(self, settings: AppSettings) -> MakerKillSwitchConfig:
        return MakerKillSwitchConfig(
            window_hours=settings.maker_kill_switch_window_hours,
            min_capture_rate=settings.maker_kill_switch_min_capture_rate,
            min_fills_for_decision=settings.maker_kill_switch_min_fills,
        )

    @provide
    def maker_kill_switch_monitor(
        self,
        uow_factory: UowFactory,
        maker_halt_switch: MakerHaltSwitch,
        clock: Clock,
        config: MakerKillSwitchConfig,
    ) -> MakerKillSwitchMonitor:
        return MakerKillSwitchMonitor(
            uow_factory=uow_factory,
            halt_switch=maker_halt_switch,
            clock=clock,
            config=config,
        )

    @provide
    def entry_price_caps(self, settings: AppSettings) -> EntryPriceCaps:
        """Per-venue IOC price cap in bps (None = legacy MARKET entries)."""
        from bot.infrastructure.exchanges.entry_price_cap import resolve_entry_price_caps

        return EntryPriceCaps(resolve_entry_price_caps(settings, all_profiles()) or {})

    @provide
    def half_spread_bps(self) -> _HalfSpreadBpsMap:
        """Per-exchange half-spread bps from ExchangeProfile registry."""
        return {Exchange(name): p.half_spread_bps for name, p in all_profiles().items()}

    @provide
    def scan(
        self,
        rates: RateRepository,
        gateways: GatewayRegistry,
        fees: FeeProvider,
        volatility: VolatilityChecker,
        liquidity: LiquidityChecker,
        clock: Clock,
        rate_svc: RatePersistenceService,
        filter_svc: OpportunityFilter,
        scorer: CompositeScorer,
        filter_config: FilterConfig,
        tradability: TradabilityChecker,
        symbol_filters: SymbolFiltersProvider,
        half_spread_bps: _HalfSpreadBpsMap,
        market_stability: MarketStabilityChecker,
    ) -> ScanOpportunitiesUseCase:
        # Entry guard fed by the announcements watcher's hot-reloaded file.
        # Constructed here (not a provider) - file-backed, no deps.
        from bot.infrastructure.market_data.delisting_blacklist import PendingDelistingsFile

        return ScanOpportunitiesUseCase(
            rates=rates,
            gateways=dict(gateways),
            fees=fees,
            liquidity=liquidity,
            volatility=volatility,
            clock=clock,
            tradability=tradability,
            symbol_filters=symbol_filters,
            rate_service=rate_svc,
            filter_service=filter_svc,
            scorer=scorer,
            filter_config=filter_config,
            half_spread_bps_by_exchange=half_spread_bps,
            market_stability=market_stability,
            pending_delistings=PendingDelistingsFile(),
        )

    @provide
    def margin_monitor(
        self,
        gateways: GatewayRegistry,
        settings: AppSettings,
    ) -> MarginMonitorUseCase:
        return MarginMonitorUseCase(
            gateways=dict(gateways),
            max_margin_ratio=settings.max_margin_ratio,
            min_free_equity=settings.min_free_equity,
        )

    @provide
    def daily_pnl_tracker(
        self,
        uow_factory: UowFactory,
        clock: Clock,
        settings: AppSettings,
    ) -> DailyPnLTracker:
        return DailyPnLTracker(
            uow_factory=uow_factory,
            clock=clock,
            day_rollover_hour_utc=settings.day_rollover_hour_utc,
        )

    @provide
    def kill_switch(
        self,
        halt_switch: HaltSwitch,
        daily_pnl: DailyPnLTracker,
        margin_monitor: MarginMonitorUseCase,
        settings: AppSettings,
    ) -> KillSwitchUseCase:
        return KillSwitchUseCase(
            halt_switch=halt_switch,
            daily_pnl=daily_pnl,
            margin_monitor=margin_monitor,
            daily_loss_limit_usd=settings.daily_loss_limit_usd,
        )

    @provide
    def gate_state_writer(
        self, settings: AppSettings
    ) -> GateStateWriter:  # pragma: no cover - DI factory; container test exercises end-to-end
        from bot.infrastructure.safety.json_gate_state_writer import JsonGateStateWriter

        return JsonGateStateWriter(settings.gate_state_path)

    @provide
    def entry_scan_writer(
        self, settings: AppSettings
    ) -> EntryScanWriter:  # pragma: no cover - DI factory; container test exercises end-to-end
        from bot.infrastructure.safety.json_entry_scan_writer import JsonEntryScanWriter

        return JsonEntryScanWriter(entry_scan_path(Path(settings.gate_state_path)))

    @provide
    def write_gate_state(  # pragma: no cover - DI factory; container test exercises end-to-end
        self,
        writer: GateStateWriter,
        halt_switch: HaltSwitch,
        kill_switch: KillSwitchUseCase,
        margin_monitor: MarginMonitorUseCase,
        gateways: GatewayRegistry,
        settings: AppSettings,
    ) -> WriteGateStateUseCase:
        return WriteGateStateUseCase(
            writer=writer,
            halt_switch=halt_switch,
            kill_switch=kill_switch,
            margin_monitor=margin_monitor,
            max_margin_ratio=float(settings.max_margin_ratio),
            exchanges=list(gateways.keys()),
        )

    @provide
    def bot_heartbeat_writer(
        self, settings: AppSettings
    ) -> BotHeartbeatWriter:  # pragma: no cover - DI factory; container test exercises end-to-end
        from bot.infrastructure.safety.json_bot_heartbeat_writer import JsonBotHeartbeatWriter

        return JsonBotHeartbeatWriter(settings.bot_heartbeat_path)

    @provide
    def write_bot_heartbeat(  # pragma: no cover - DI factory; container test exercises end-to-end
        self,
        writer: BotHeartbeatWriter,
        halt_switch: HaltSwitch,
    ) -> WriteBotHeartbeatUseCase:
        # Build tag surfaced in the heartbeat.
        return WriteBotHeartbeatUseCase(
            writer=writer,
            halt_switch=halt_switch,
            version=_stamped_version(),
        )

    @provide
    def funding_submitter(self, settings: AppSettings, simulated: SimulatedCapitalHolder) -> FundingSubmitter | None:
        """Treasury intake adapter - None when disabled (default)."""
        if not settings.treasury_funding_enabled or settings.treasury_funding_amount_usd <= 0:
            return None
        # Dry_run with books asks the in-process simulator instead of the real
        # intake -- same port, same planner, no rails and no money.
        if simulated.treasury is not None:
            return simulated.treasury
        if settings.trading_mode is TradingMode.DRY_RUN:
            logger.warning(
                "dry_run_funding_submitter_disabled",
                reason="no simulated capital configured; refusing the real treasury intake",
            )
            return None
        from datetime import UTC, datetime

        from bot.infrastructure.treasury.funding_submitter_adapter import TreasuryFundingSubmitter
        from treasury.contract import build_funding_intent_client

        db_url = settings.treasury_db_url or settings.database.state_db_url
        client = build_funding_intent_client(db_url=db_url, clock=lambda: datetime.now(UTC))
        return TreasuryFundingSubmitter(client)

    @provide
    def open_position(
        self,
        uow_factory: UowFactory,
        gateways: GatewayRegistry,
        bus: EventBus,
        notifier: Notifier,
        clock: Clock,
        validator: EntryValidator,
        fee_provider: FeeProvider,
        positions: PositionRepository,
        settings: AppSettings,
        symbol_filters: SymbolFiltersProvider,
        kill_switch: KillSwitchUseCase,
        executor: ExecutorPort,
        maker_config: MakerConfig,
        maker_halt_switch: MakerHaltSwitch,
        funding_submitter: FundingSubmitter | None,
        entry_price_caps: EntryPriceCaps,
    ) -> OpenPositionUseCase:
        return OpenPositionUseCase(
            uow_factory=uow_factory,
            gateways=dict(gateways),
            event_bus=bus,
            notifier=notifier,
            clock=clock,
            validator=validator,
            fee_provider=fee_provider,
            positions=positions,
            symbol_filters=symbol_filters,
            max_positions=settings.max_positions,
            kill_switch=kill_switch,
            # v6: pre-flight set_leverage on every open. settings.leverage is
            # already wired from JSON config (loader.py).
            target_leverage=int(settings.leverage),
            margin_mode="cross",
            # Pre-fill freshness tolerance. Re-quotes both legs before placing
            # the long order; rejects with ENTRY_BASIS_WORSE_THAN_EXPECTED if
            # basis drifted by more than this fraction since the scan tick.
            max_basis_deterioration=settings.max_basis_deterioration_pct,
            # Wired but dormant unless maker_config.enabled.
            executor=executor,
            maker_config=maker_config,
            # Auto-disable: if the monitor arms this file-based switch, use
            # case reverts to legacy MARKET path on this open.
            maker_halt_switch=maker_halt_switch,
            # Treasury intake. Wired when `treasury_funding_enabled=true` and
            # `treasury_funding_amount_usd>0`; otherwise both are no-ops.
            funding_submitter=funding_submitter,
            funding_amount_usd=settings.treasury_funding_amount_usd,
            funding_currency=settings.treasury_funding_currency,
            funding_currency_by_venue=settings.treasury_funding_currency_by_venue,
            # Deficit-aware: top a starved venue up to the entry gate
            # (min_free_equity), so "funded" == "passes the gate == can fund a
            # full leg". Floored at treasury_funding_amount_usd.
            funding_target_usd=settings.min_free_equity,
            # LIMIT IOC entry legs capped at mid * (1 +/- bps). None keeps the
            # naked-MARKET path.
            entry_price_caps=entry_price_caps or None,
        )

    @provide
    def reconcile_orders(
        self,
        uow_factory: UowFactory,
        gateways: GatewayRegistry,
        notifier: Notifier,
        clock: Clock,
    ) -> ReconcileOrdersUseCase:
        return ReconcileOrdersUseCase(  # pragma: no cover - DI factory wiring
            uow_factory=uow_factory,
            gateways=dict(gateways),
            notifier=notifier,
            clock=clock,
        )

    @provide
    def reconcile_order_fees(
        self,
        uow_factory: UowFactory,
        gateways: GatewayRegistry,
        fee_provider: FeeProvider,
        clock: Clock,
    ) -> ReconcileOrderFeesUseCase:
        return ReconcileOrderFeesUseCase(  # pragma: no cover - DI factory wiring
            uow_factory=uow_factory,
            gateways=dict(gateways),
            fee_provider=fee_provider,
            clock=clock,
        )

    @provide
    def close_position(
        self,
        uow_factory: UowFactory,
        gateways: GatewayRegistry,
        bus: EventBus,
        notifier: Notifier,
        clock: Clock,
        fee_provider: FeeProvider,
        executor: ExecutorPort,
        maker_config: MakerConfig,
        maker_halt_switch: MakerHaltSwitch,
        settings: AppSettings,
    ) -> ClosePositionUseCase:
        return ClosePositionUseCase(
            uow_factory=uow_factory,
            gateways=dict(gateways),
            event_bus=bus,
            notifier=notifier,
            clock=clock,
            fee_provider=fee_provider,
            executor=executor,
            maker_config=maker_config,
            maker_halt_switch=maker_halt_switch,
            failure_tracker=CloseFailureTracker(
                clock=clock,
                alert_after_attempts=settings.close_stuck_alert_after_attempts,
                remind_hours=settings.close_stuck_remind_hours,
            ),
        )

    @provide
    def evaluate_exits(
        self,
        positions: PositionRepository,
        rates: RateRepository,
        gateways: GatewayRegistry,
        fees: FeeProvider,
        liquidity: LiquidityChecker,
        watermarks: InversionWatermarkStore,
        clock: Clock,
        rate_svc: RatePersistenceService,
        policy: ExitPolicy,
        settings: AppSettings,
        filter_config: FilterConfig,
        half_spread_bps: _HalfSpreadBpsMap,
        ledger: FundingLedger,
    ) -> EvaluateExitsUseCase:
        from bot.domain.services.liquidation_policy import CrossMarginPolicy, LiquidationPolicy

        # The cross model reads each venue's account; "isolated" keeps the
        # per-leg model (the backtester's, and the documented revert).
        cross_margin = (
            CrossMarginPolicy(maintenance_rate=settings.maintenance_margin_rate)
            if settings.margin_model == "cross"
            else None
        )
        return EvaluateExitsUseCase(
            positions=positions,
            rates=rates,
            gateways=dict(gateways),
            fees=fees,
            liquidity=liquidity,
            watermarks=watermarks,
            clock=clock,
            rate_service=rate_svc,
            exit_policy=policy,
            liquidation_policy=LiquidationPolicy(leverage=settings.leverage),
            cross_margin_policy=cross_margin,
            position_size_usd=settings.position_size_usd,
            filter_config=filter_config,
            half_spread_bps_by_exchange=half_spread_bps,
            funding_ledger=ledger,
        )

    @provide
    def accrue_funding(
        self,
        uow_factory: UowFactory,
        positions: PositionRepository,
        gateways: GatewayRegistry,
        ledger: FundingLedger,
        bus: EventBus,
        clock: Clock,
    ) -> AccrueFundingUseCase:
        return AccrueFundingUseCase(
            uow_factory=uow_factory,
            positions=positions,
            gateways=dict(gateways),
            ledger=ledger,
            event_bus=bus,
            clock=clock,
        )

    @provide
    def position_checker(
        self,
        gateways: GatewayRegistry,
    ) -> ExchangePositionChecker:
        return ExchangePositionChecker(gateways=dict(gateways))

    @provide
    def startup_reconciler(
        self,
        positions: PositionRepository,
        checker: ExchangePositionChecker,
        notifier: Notifier,
    ) -> StartupReconciler:
        return StartupReconciler(
            positions=positions,
            checker=checker,
            notifier=notifier,
        )

    @provide
    def monitor_position_legs(
        self,
        positions: PositionRepository,
        checker: ExchangePositionChecker,
        tradability: TradabilityChecker,
    ) -> MonitorPositionLegsUseCase:
        # The market list is the authoritative half of the check: the quote
        # probe alone read phemex's delisting as an availability blip for a
        # week. Same checker the scanner uses for entry.
        return MonitorPositionLegsUseCase(positions=positions, checker=checker, tradability=tradability)

    @provide
    def tick_orchestrator(
        self,
        settings: AppSettings,
        scan_uc: ScanOpportunitiesUseCase,
        open_uc: OpenPositionUseCase,
        close_uc: ClosePositionUseCase,
        evaluate_uc: EvaluateExitsUseCase,
        accrue_uc: AccrueFundingUseCase,
        positions: PositionRepository,
        funding_simulator: FundingSimulator,
        sizer: PositionSizer,
        margin_monitor_uc: MarginMonitorUseCase,
        gateways: GatewayRegistry,
        basis_range_reader: BasisRangeReader,
        rejection_recorder: EntryRejectionRecorder,
        symbol_filters: SymbolFiltersProvider,
        entry_scan_writer: EntryScanWriter,
    ) -> TickOrchestrator:
        return TickOrchestrator(  # pragma: no cover - DI factory wiring
            settings=settings,
            scan_uc=scan_uc,
            open_uc=open_uc,
            close_uc=close_uc,
            evaluate_uc=evaluate_uc,
            accrue_uc=accrue_uc,
            positions=positions,
            funding_simulator=funding_simulator,
            sizer=sizer,
            margin_monitor_uc=margin_monitor_uc,
            gateways=dict(gateways),
            basis_range_reader=basis_range_reader,
            rejection_recorder=rejection_recorder,
            symbol_filters=symbol_filters,
            entry_scan_writer=entry_scan_writer,
        )
