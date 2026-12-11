"""Dishka dependency injection providers."""

from dishka import AsyncContainer, Provider, Scope, from_context, provide

from data_daemon.application.collect_funding import CollectFundingRatesHandler
from data_daemon.application.collect_latest_prices import CollectLatestPricesHandler
from data_daemon.application.collect_liquidity import CollectLiquidityHandler
from data_daemon.application.collect_prices import CollectPricesHandler
from data_daemon.application.daemon_service import DaemonService
from data_daemon.application.error_counters import ErrorCounters
from data_daemon.application.queries import GetStatsQuery
from data_daemon.application.rate_budget import RateBudgetBoard
from data_daemon.application.settings import DaemonSettings
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    HeartbeatWriter,
    LiquiditySource,
    MarketDataWriter,
    PriceSource,
    WatchlistStore,
)
from data_daemon.infrastructure.exchanges.ccxt_cex_source import create_cex_source
from data_daemon.infrastructure.exchanges.ccxt_dex_source import create_dex_source
from data_daemon.infrastructure.exchanges.retrying_source import RetryingSource
from data_daemon.infrastructure.persistence.json_heartbeat_writer import (
    JsonHeartbeatWriter,
)
from data_daemon.infrastructure.persistence.json_watchlist_store import (
    JsonWatchlistStore,
)
from data_daemon.infrastructure.persistence.parquet_funding_rate_reader import ParquetFundingRateReader
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter


class ExchangeBundle:
    """Internal grouping so Dishka can build all sources once, then slice them by port interface."""

    def __init__(self, sources: list) -> None:
        self.all = sources


class DaemonProvider(Provider):
    scope = Scope.APP

    settings = from_context(DaemonSettings, scope=Scope.APP)

    # persistence

    @provide
    def market_data_writer(self, settings: DaemonSettings) -> MarketDataWriter:
        writer = ParquetMarketDataWriter(settings.data_dir)
        writer.initialize()
        return writer

    @provide
    def watchlist_store(self, settings: DaemonSettings) -> WatchlistStore:
        return JsonWatchlistStore(path=settings.watchlist_file)

    @provide
    def heartbeat_writer(self, settings: DaemonSettings) -> HeartbeatWriter:
        return JsonHeartbeatWriter(settings.heartbeat_file)

    @provide
    def rate_budget_board(self) -> RateBudgetBoard:
        # One board per daemon: collectors record, the heartbeat reads, the
        # enrichment hold consults.
        return RateBudgetBoard()

    @provide
    def error_counters(self, settings: DaemonSettings) -> ErrorCounters:
        # Per-source rolling-hour buckets. Sources include both CEX and DEX
        # exchanges; collectors bump on caught exceptions, daemon_service
        # snapshots into the heartbeat each tick.
        return ErrorCounters(
            sources=(*settings.cex_exchanges, *settings.dex_exchanges),
        )

    # exchanges

    @provide
    def exchange_sources(
        self,
        settings: DaemonSettings,
    ) -> ExchangeBundle:
        """Build all sources, each wrapped with retry decorator."""
        sources: list[RetryingSource] = []

        for name in settings.cex_exchanges:
            inner = create_cex_source(
                name=name,
                depth_range_pct=settings.depth_range_pct,
            )
            sources.append(RetryingSource(inner))

        for name in settings.dex_exchanges:
            dex_inner = create_dex_source(name, depth_range_pct=settings.depth_range_pct)
            sources.append(RetryingSource(dex_inner))

        return ExchangeBundle(sources)

    @provide
    def funding_sources(self, bundle: ExchangeBundle) -> list[FundingSource]:
        return [s for s in bundle.all if isinstance(s, FundingSource)]

    @provide
    def price_sources(self, bundle: ExchangeBundle) -> list[PriceSource]:
        return [s for s in bundle.all if isinstance(s, PriceSource)]

    @provide
    def liquidity_sources(self, bundle: ExchangeBundle) -> list[LiquiditySource]:
        return [s for s in bundle.all if isinstance(s, LiquiditySource)]

    @provide
    def connections(self, bundle: ExchangeBundle) -> list[ExchangeConnection]:
        return [s for s in bundle.all if isinstance(s, ExchangeConnection)]

    # handlers

    @provide
    def funding_handler(
        self,
        sources: list[FundingSource],
        writer: MarketDataWriter,
        counters: ErrorCounters,
    ) -> CollectFundingRatesHandler:
        return CollectFundingRatesHandler(sources, writer, counters=counters)

    @provide
    def prices_handler(
        self,
        sources: list[PriceSource],
        writer: MarketDataWriter,
        counters: ErrorCounters,
    ) -> CollectPricesHandler:
        return CollectPricesHandler(sources, writer, counters=counters)

    @provide
    def latest_prices_handler(
        self,
        settings: DaemonSettings,
        sources: list[PriceSource],
    ) -> CollectLatestPricesHandler:  # pragma: no cover - DI factory wiring
        from data_daemon.infrastructure.persistence.latest_prices_writer import JsonLatestPricesWriter

        return CollectLatestPricesHandler(sources, JsonLatestPricesWriter(settings.latest_prices_file))

    @provide
    def liquidity_handler(
        self,
        sources: list[LiquiditySource],
        writer: MarketDataWriter,
        store: WatchlistStore,
        settings: DaemonSettings,
        counters: ErrorCounters,
        rate_budget: RateBudgetBoard,
    ) -> CollectLiquidityHandler:
        # Wire the parquet-backed funding reader only if spread-based seeding
        # is enabled (otherwise the handler falls back to OI ranking).
        funding_reader = (
            ParquetFundingRateReader(settings.funding_rates_path)
            if settings.watchlist_seed_by_funding_spread
            else None
        )
        return CollectLiquidityHandler(
            sources=sources,
            writer=writer,
            watchlist_store=store,
            watchlist_ttl_hours=settings.watchlist_ttl_hours,
            depth_range_pct=settings.depth_range_pct,
            max_enrichment_pairs=settings.watchlist_max_pairs,
            funding_reader=funding_reader,
            funding_lookback_hours=settings.watchlist_funding_lookback_hours,
            counters=counters,
            rate_budget=rate_budget,
        )

    # queries

    @provide
    def stats_query(self, writer: MarketDataWriter) -> GetStatsQuery:  # pragma: no cover - DI factory wiring
        return GetStatsQuery(writer)

    # daemon

    @provide
    def daemon_service(
        self,
        settings: DaemonSettings,
        connections: list[ExchangeConnection],
        heartbeat: HeartbeatWriter,
        funding: CollectFundingRatesHandler,
        prices: CollectPricesHandler,
        liquidity: CollectLiquidityHandler,
        counters: ErrorCounters,
        rate_budget: RateBudgetBoard,
        latest_prices: CollectLatestPricesHandler,
    ) -> DaemonService:
        return DaemonService(
            settings=settings,
            connections=connections,
            heartbeat_writer=heartbeat,
            funding_handler=funding,
            prices_handler=prices,
            liquidity_handler=liquidity,
            error_counters=counters,
            rate_budget=rate_budget,
            latest_prices_handler=latest_prices,
        )


# container factories


def create_production_container(
    settings: DaemonSettings,
    *extra_providers: Provider,
) -> AsyncContainer:
    """Build the production async container."""
    from dishka import make_async_container

    return make_async_container(
        DaemonProvider(),
        *extra_providers,
        context={DaemonSettings: settings},
    )


def create_test_container(
    settings: DaemonSettings,
    *override_providers: Provider,
) -> AsyncContainer:
    """Build a container for integration tests."""
    from dishka import make_async_container

    return make_async_container(
        DaemonProvider(),
        *override_providers,
        context={DaemonSettings: settings},
    )
