"""Container factory - assembles all Dishka providers into an AsyncContainer."""

from dishka import AsyncContainer, make_async_container

from bot.di.providers.config import ConfigProvider
from bot.di.providers.domain_services import DomainServicesProvider
from bot.di.providers.exchanges import ExchangeProvider
from bot.di.providers.infra import InfraProvider
from bot.di.providers.market_data import MarketDataProvider
from bot.di.providers.persistence import PersistenceProvider
from bot.di.providers.use_cases import UseCasesProvider


def make_container(raw_config: dict) -> AsyncContainer:
    """Build the DI container from a raw config dict."""
    return make_async_container(
        ConfigProvider(raw_config),
        InfraProvider(),
        PersistenceProvider(),
        MarketDataProvider(),
        ExchangeProvider(),
        DomainServicesProvider(),
        UseCasesProvider(),
    )
