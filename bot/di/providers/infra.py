"""InfraProvider - non-persistence infrastructure singletons."""

from dishka import Provider, Scope, provide

from bot.application.ports.basis_range_reader import BasisRangeReader
from bot.application.ports.clock import Clock
from bot.application.ports.event_bus import EventBus
from bot.application.ports.funding_interval_provider import FundingIntervalProvider
from bot.application.ports.funding_simulator import FundingSimulator
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.ports.liquidity_checker import LiquidityChecker
from bot.application.ports.notifier import Notifier
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.tradability_checker import TradabilityChecker
from bot.application.ports.volatility_checker import VolatilityChecker
from bot.di.types import GatewayRegistry
from bot.domain.events.position_events import (
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)
from bot.infrastructure.clock.system_clock import SystemClock
from bot.infrastructure.config.loader import AppSettings
from bot.infrastructure.events.in_memory_event_bus import InMemoryEventBus
from bot.infrastructure.events.subscribers import (
    LoggingSubscriber,
    TelegramEventSubscriber,
)
from bot.infrastructure.funding.dry_run_funding_simulator import DryRunFundingSimulator
from bot.infrastructure.funding.null_funding_simulator import NullFundingSimulator
from bot.infrastructure.liquidity.null_liquidity_checker import NullLiquidityChecker
from bot.infrastructure.liquidity.parquet_liquidity_checker import (
    LiquidityThresholds,
    ParquetLiquidityChecker,
)
from bot.infrastructure.market_data.ccxt_tradability_checker import CcxtTradabilityChecker
from bot.infrastructure.market_data.exchange_api_interval_provider import (
    ExchangeApiIntervalProvider,
)
from bot.infrastructure.notifications.notifiers import LogNotifier, TelegramNotifier
from bot.infrastructure.safety.file_halt_switch import FileHaltSwitch, MakerHaltSwitch
from bot.infrastructure.sizing.parquet_basis_range_reader import ParquetBasisRangeReader
from bot.infrastructure.volatility.null_volatility_checker import NullVolatilityChecker
from bot.infrastructure.volatility.parquet_volatility_checker import (
    ParquetVolatilityChecker,
    VolatilityThresholds,
)


class InfraProvider(Provider):
    """APP-scoped singletons for cross-cutting infrastructure."""

    scope = Scope.APP

    @provide
    def clock(self) -> Clock:
        return SystemClock()

    @provide
    def event_bus(self, notifier: Notifier) -> EventBus:
        bus = InMemoryEventBus()

        # Wire domain event subscribers (cross-cutting logging + notifications)
        log_sub = LoggingSubscriber()
        tg_sub = TelegramEventSubscriber(notifier)
        for event_type in (PositionOpened, PositionClosed, FundingAccrued):
            bus.subscribe(event_type, log_sub.handle)
        for event_type in (PositionOpened, PositionClosed):
            bus.subscribe(event_type, tg_sub.handle)

        return bus

    @provide
    def notifier(self, settings: AppSettings) -> Notifier:
        if settings.telegram.enabled:  # pragma: no cover - live-only Telegram branch
            return TelegramNotifier(
                bot_token=settings.telegram.bot_token,
                chat_id=settings.telegram.chat_id,
            )
        return LogNotifier()

    @provide
    def funding_interval_provider(self, clock: Clock) -> FundingIntervalProvider:
        return ExchangeApiIntervalProvider(clock=clock, proxies={})

    @provide
    def funding_simulator(  # pragma: no cover - DI factory; both branches exercised by integration tests
        self,
        settings: AppSettings,
        positions: PositionRepository,
        rates: RateRepository,
        gateways: GatewayRegistry,
        clock: Clock,
        interval_provider: FundingIntervalProvider,
    ) -> FundingSimulator:
        if settings.dry_run:
            from bot.infrastructure.market_data.parquet_settlement_prices import ParquetSettlementPrices

            return DryRunFundingSimulator(
                positions=positions,
                rates=rates,
                gateways=dict(gateways),
                clock=clock,
                # Price each settlement at the hour's mark, not entry.
                settlement_prices=ParquetSettlementPrices(settings.data.prices_path),
                interval_provider=interval_provider,
            )
        return NullFundingSimulator()

    @provide
    def tradability_checker(self, settings: AppSettings) -> TradabilityChecker:
        checker: TradabilityChecker = CcxtTradabilityChecker()
        if any(e.name == "hyperliquid" for e in (*settings.trading_dex, *settings.trading_cex)):
            # An asset at HL's open-interest cap rejects any order that grows
            # OI - same meaning as "inactive" to the scan, so it rides the same
            # port instead of a new seam.
            from bot.infrastructure.exchanges.hyperliquid.oi_cap import HyperliquidOiCapGuard

            checker = HyperliquidOiCapGuard(checker)
        if any(e.name == "phemex" for e in (*settings.trading_dex, *settings.trading_cex)):
            from bot.infrastructure.exchanges.phemex.oi_cap import PhemexOiCapGuard

            checker = PhemexOiCapGuard(checker)
        return checker

    @provide
    def liquidity_checker(
        self, settings: AppSettings
    ) -> LiquidityChecker:  # pragma: no cover - DI factory; container test exercises end-to-end
        if not settings.liquidity_check_enabled:
            return NullLiquidityChecker()
        return ParquetLiquidityChecker(
            liquidity_path=settings.data.liquidity_path,
            thresholds=LiquidityThresholds(
                min_oi_multiple=settings.liquidity_min_oi_multiple,
                min_depth_ratio=settings.liquidity_min_depth_ratio,
                max_bid_ask_pct=settings.liquidity_max_bid_ask_pct,
                max_long_spread_pct=settings.liquidity_max_long_spread_pct,
                max_short_spread_pct=settings.liquidity_max_short_spread_pct,
                long_spread_hard_cap=settings.liquidity_long_spread_hard_cap,
                short_spread_hard_cap=settings.liquidity_short_spread_hard_cap,
                refuse_unmeasured=settings.liquidity_refuse_unmeasured,
            ),
            blocking=settings.liquidity_blocking,
        )

    @provide
    def volatility_checker(
        self, settings: AppSettings
    ) -> VolatilityChecker:  # pragma: no cover - DI factory; container test exercises end-to-end
        if not settings.volatility_check_enabled:
            return NullVolatilityChecker()
        return ParquetVolatilityChecker(
            prices_path=settings.data.prices_path,
            thresholds=VolatilityThresholds(
                max_annualized_vol=settings.volatility_max_annualized,
                window_hours=settings.volatility_window_hours,
            ),
            blocking=settings.volatility_blocking,
        )

    @provide
    def basis_range_reader(self, settings: AppSettings) -> BasisRangeReader:  # pragma: no cover - DI factory
        """Pre-entry 24h basis range reader. Always provided - sizing toggled via
        settings.basis_range_size_*; reader is cheap when unused (lazy refresh on first call).
        """
        return ParquetBasisRangeReader(prices_path=settings.data.prices_path)

    @provide
    def halt_switch(self, settings: AppSettings) -> HaltSwitch:
        """File-based halt switch. Presence of the configured file halts trading; `/halt` and `/resume`
        Telegram commands (and SSH `touch`) manipulate it.
        """
        return FileHaltSwitch(settings.halt_file_path)

    @provide
    def maker_halt_switch(self, settings: AppSettings) -> MakerHaltSwitch:
        return MakerHaltSwitch(settings.maker_halt_file)
