"""MarketDataProvider -- DI wiring for SymbolFiltersProvider, SymbolFiltersBootstrap, and (future)
market-data-shaped ports. Kept separate from ExchangeProvider because filters are an artifact of
symbol metadata rather than trading transport.
"""

from __future__ import annotations

from dishka import Provider, Scope, provide

from bot.application.ports.market_stability import MarketStabilityChecker
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.settings import AppSettings
from bot.di.providers.exchanges import AsterV3ApiHolder
from bot.di.types import GatewayRegistry
from bot.infrastructure.market_data.in_memory_symbol_filters import (
    InMemorySymbolFiltersProvider,
)
from bot.infrastructure.market_data.symbol_filters_bootstrap import (
    SymbolFiltersBootstrap,
)


class MarketDataProvider(Provider):
    """Provides SymbolFiltersProvider (empty at construction; populated by
    SymbolFiltersBootstrap.bootstrap() at startup in __main__) and the bootstrap service that owns
    the loader lifecycle.
    """

    scope = Scope.APP

    @provide
    def symbol_filters(self) -> SymbolFiltersProvider:
        return InMemorySymbolFiltersProvider()

    @provide
    def symbol_filters_bootstrap(  # pragma: no cover - DI factory; covered by container integration tests
        self,
        filters_provider: SymbolFiltersProvider,
        gateway_registry: GatewayRegistry,
        settings: AppSettings,
        aster_api_holder: AsterV3ApiHolder,
    ) -> SymbolFiltersBootstrap:
        # all_exchanges = trading_dex + trading_cex, matching the construction
        # loop in ExchangeProvider.gateways. Order doesn't matter; per-exchange
        # failures are isolated.
        all_exchanges = tuple(settings.trading_dex) + tuple(settings.trading_cex)
        return SymbolFiltersBootstrap(
            filters_provider=filters_provider,
            gateway_registry=gateway_registry,
            all_exchanges=all_exchanges,
            aster_api_holder=aster_api_holder,
        )

    @provide
    def market_stability(  # pragma: no cover - DI factory; covered by container integration tests
        self,
        bootstrap: SymbolFiltersBootstrap,
    ) -> MarketStabilityChecker:
        # The registry the bootstrap's loaders report into; the scan consults
        # the same instance.
        return bootstrap.stability
