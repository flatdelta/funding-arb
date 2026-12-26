"""Dishka providers for trading_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.trading_view.application.interactors.comparisons_queries import GetComparisonsInteractor
from api.trading_view.application.interactors.friction_queries import GetFailedEntryFrictionInteractor
from api.trading_view.application.interactors.positions_queries import (
    GetOpenPositionsInteractor,
    GetPositionInteractor,
)
from api.trading_view.application.interactors.rejections_queries import GetEntryRejectionsInteractor
from api.trading_view.application.interactors.trades_queries import (
    GetPnLDailyInteractor,
    GetPnLSummaryInteractor,
    ListTradesInteractor,
)
from api.trading_view.application.ports import (
    ComparisonsPort,
    EntryRejectionsPort,
    InitialCapitalPort,
    OrphanOrdersPort,
    PositionsPort,
    TakerFeesPort,
    TradesPort,
)
from api.trading_view.infrastructure.comparisons_reader import ComparisonsReader
from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
from api.trading_view.infrastructure.entry_rejections_reader import EntryRejectionsReader
from api.trading_view.infrastructure.equity_reader import InitialCapitalReader
from api.trading_view.infrastructure.latest_funding_reader import LatestFundingReader
from api.trading_view.infrastructure.latest_liquidity_reader import LatestLiquidityReader
from api.trading_view.infrastructure.latest_prices_reader import LatestPricesReader
from api.trading_view.infrastructure.orphan_orders_reader import OrphanOrdersReader
from api.trading_view.infrastructure.positions_reader import PositionsReader
from api.trading_view.infrastructure.taker_fees import TakerFeeRegistry
from api.trading_view.infrastructure.trades_reader import TradesReader


class TradingViewProvider(Provider):
    """Feature providers only - the BotEngineRegistry these readers consume comes from
    ApiPlatformProvider, never from another feature module.
    """

    scope = Scope.APP

    @provide
    def dex_venues_registry(self, settings: ApiSettings) -> DexVenuesRegistry:
        return DexVenuesRegistry({mode: cfg.config_path for mode, cfg in settings.bot_modes.items()})

    @provide
    def taker_fee_registry(self, settings: ApiSettings) -> TakerFeesPort:
        return TakerFeeRegistry({mode: cfg.config_path for mode, cfg in settings.bot_modes.items()})

    @provide
    def initial_capital_reader(self, settings: ApiSettings) -> InitialCapitalPort:
        return InitialCapitalReader({mode: cfg.config_path for mode, cfg in settings.bot_modes.items()})

    @provide
    def latest_prices_reader(self, settings: ApiSettings) -> LatestPricesReader:
        return LatestPricesReader(settings.prices_path)

    @provide
    def latest_funding_reader(self, settings: ApiSettings) -> LatestFundingReader:
        return LatestFundingReader(settings.funding_path)

    @provide
    def latest_liquidity_reader(self, settings: ApiSettings) -> LatestLiquidityReader:
        return LatestLiquidityReader(settings.liquidity_path)

    @provide
    def positions_reader(
        self,
        registry: BotEngineRegistry,
        dex_venues: DexVenuesRegistry,
        latest_prices: LatestPricesReader,
        latest_funding: LatestFundingReader,
        latest_liquidity: LatestLiquidityReader,
    ) -> PositionsPort:
        return PositionsReader(registry, dex_venues, latest_prices, latest_funding, latest_liquidity)

    @provide
    def trades_reader(self, registry: BotEngineRegistry, dex_venues: DexVenuesRegistry) -> TradesPort:
        return TradesReader(registry, dex_venues)

    @provide
    def orphan_orders_reader(self, registry: BotEngineRegistry) -> OrphanOrdersPort:
        return OrphanOrdersReader(registry)

    @provide
    def comparisons_reader(self, registry: BotEngineRegistry) -> ComparisonsPort:
        return ComparisonsReader(registry)

    @provide
    def comparisons_interactor(self, reader: ComparisonsPort) -> GetComparisonsInteractor:
        return GetComparisonsInteractor(reader)

    @provide
    def entry_rejections_reader(self, registry: BotEngineRegistry) -> EntryRejectionsPort:
        return EntryRejectionsReader(registry)

    @provide
    def entry_rejections_interactor(self, reader: EntryRejectionsPort) -> GetEntryRejectionsInteractor:
        return GetEntryRejectionsInteractor(reader)

    @provide
    def failed_entry_friction_interactor(
        self,
        reader: OrphanOrdersPort,
        taker_fees: TakerFeesPort,
    ) -> GetFailedEntryFrictionInteractor:
        return GetFailedEntryFrictionInteractor(reader, taker_fees)

    @provide
    def open_positions_interactor(
        self,
        positions: PositionsPort,
        trades: TradesPort,
        capital: InitialCapitalPort,
    ) -> GetOpenPositionsInteractor:
        return GetOpenPositionsInteractor(positions, trades, capital)

    @provide
    def position_interactor(self, reader: PositionsPort) -> GetPositionInteractor:
        return GetPositionInteractor(reader)

    @provide
    def list_trades_interactor(self, reader: TradesPort, capital: InitialCapitalPort) -> ListTradesInteractor:
        return ListTradesInteractor(reader, capital)

    @provide
    def pnl_summary_interactor(self, reader: TradesPort, capital: InitialCapitalPort) -> GetPnLSummaryInteractor:
        return GetPnLSummaryInteractor(reader, capital)

    @provide
    def pnl_daily_interactor(self, reader: TradesPort, capital: InitialCapitalPort) -> GetPnLDailyInteractor:
        return GetPnLDailyInteractor(reader, capital)
