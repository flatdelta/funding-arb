"""DI container tests - Dishka mock-provider pattern."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
from dishka import AsyncContainer, Provider, Scope, provide

from data_daemon.application.daemon_service import DaemonService
from data_daemon.application.settings import DaemonSettings
from data_daemon.di import (
    create_production_container,
    create_test_container,
)
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    HeartbeatWriter,
    LiquiditySource,
    MarketDataWriter,
    PriceSource,
    WatchlistStore,
)
from data_daemon.tests import (
    FakeConnection,
    FakeFundingSource,
    FakeHeartbeatWriter,
    FakeLiquiditySource,
    FakeMarketDataWriter,
    FakePriceSource,
    FakeWatchlistStore,
    make_funding_record,
    make_liquidity_record,
    make_price_record,
)


@pytest.fixture
def settings(tmp_path) -> DaemonSettings:
    return DaemonSettings(
        cex_exchanges=("binance",),
        dex_exchanges=("aster",),
        data_dir=str(tmp_path / "market"),
        heartbeat_file=str(tmp_path / "hb.json"),
        watchlist_file=str(tmp_path / "wl.json"),
    )


class MockInfraProvider(Provider):
    """Overrides infrastructure with fakes (Dishka last-writer-wins)."""

    scope = Scope.APP

    @provide
    def writer(self) -> MarketDataWriter:
        return FakeMarketDataWriter()

    @provide
    def watchlist(self) -> WatchlistStore:
        return FakeWatchlistStore()

    @provide
    def heartbeat(self) -> HeartbeatWriter:
        return FakeHeartbeatWriter()

    @provide
    def funding(self) -> list[FundingSource]:
        return [FakeFundingSource("mock", [make_funding_record()])]

    @provide
    def prices(self) -> list[PriceSource]:
        return [FakePriceSource("mock", [make_price_record()])]

    @provide
    def liquidity(self) -> list[LiquiditySource]:
        return [FakeLiquiditySource("mock", [make_liquidity_record()])]

    @provide
    def connections(self) -> list[ExchangeConnection]:
        return [FakeConnection()]


class TestProductionContainer:
    @pytest.mark.asyncio
    async def test_resolves(self, settings: DaemonSettings) -> None:
        container = create_production_container(settings)
        async with container:
            d = await container.get(DaemonService)
            assert isinstance(d, DaemonService)

    @pytest.mark.asyncio
    async def test_lighter_dex_is_wired_under_retry_decorator(self, tmp_path: Path) -> None:
        """Adding `lighter` to dex_exchanges produces a RetryingSource(LighterDexSource)."""
        from data_daemon.infrastructure.exchanges.ccxt_dex_source import (
            LighterDexSource,
        )
        from data_daemon.infrastructure.exchanges.retrying_source import (
            RetryingSource,
        )

        s = DaemonSettings(
            cex_exchanges=(),
            dex_exchanges=("lighter",),
            data_dir=str(tmp_path / "market"),
            heartbeat_file=str(tmp_path / "hb.json"),
            watchlist_file=str(tmp_path / "wl.json"),
        )
        container = create_production_container(s)
        async with container:
            funding_sources = await container.get(list[FundingSource])
            assert len(funding_sources) == 1
            wrapper = funding_sources[0]
            assert isinstance(wrapper, RetryingSource)
            assert wrapper.exchange_name == "lighter"
            assert isinstance(wrapper._inner, LighterDexSource)

    @pytest.mark.asyncio
    async def test_hyperliquid_native_dex_is_wired_under_retry_decorator(self, tmp_path: Path) -> None:
        """Hyperliquid is non-CCXT - routed through NATIVE_DEX_REGISTRY in ``create_dex_source``."""
        from data_daemon.infrastructure.exchanges.hyperliquid_source import (
            HyperliquidSource,
        )
        from data_daemon.infrastructure.exchanges.retrying_source import (
            RetryingSource,
        )

        s = DaemonSettings(
            cex_exchanges=(),
            dex_exchanges=("hyperliquid",),
            data_dir=str(tmp_path / "market"),
            heartbeat_file=str(tmp_path / "hb.json"),
            watchlist_file=str(tmp_path / "wl.json"),
        )
        container = create_production_container(s)
        async with container:
            for port in (FundingSource, PriceSource, LiquiditySource):
                sources = await container.get(list[port])  # type: ignore[valid-type]
                assert len(sources) == 1
                wrapper = sources[0]
                assert isinstance(wrapper, RetryingSource)
                assert wrapper.exchange_name == "hyperliquid"
                assert isinstance(wrapper._inner, HyperliquidSource)

            connections = await container.get(list[ExchangeConnection])
            assert len(connections) == 1
            assert connections[0].exchange_name == "hyperliquid"


class TestMockContainer:
    @pytest_asyncio.fixture
    async def container(self, settings: DaemonSettings) -> AsyncGenerator[AsyncContainer]:
        c = create_test_container(settings, MockInfraProvider())
        yield c
        await c.close()

    @pytest.mark.asyncio
    async def test_resolves(self, container: AsyncContainer) -> None:
        d = await container.get(DaemonService)
        assert isinstance(d, DaemonService)

    @pytest.mark.asyncio
    async def test_writer_is_fake(self, container: AsyncContainer) -> None:
        w = await container.get(MarketDataWriter)
        assert isinstance(w, FakeMarketDataWriter)

    @pytest.mark.asyncio
    async def test_connections_are_fake(self, container: AsyncContainer) -> None:
        d = await container.get(DaemonService)
        assert len(d._connections) == 1
        assert isinstance(d._connections[0], FakeConnection)
