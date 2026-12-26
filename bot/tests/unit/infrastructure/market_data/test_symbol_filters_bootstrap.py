"""Tests for SymbolFiltersBootstrap (post-DI-cleanup)."""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# Stub minimal CCXT module if not present in the test environment, so the local
# import inside _bootstrap_ccxt resolves.
ccxt_async_module = sys.modules.get("ccxt.async_support")
if ccxt_async_module is None:
    ccxt_async_module = ModuleType("ccxt.async_support")
    ccxt_async_module.binanceusdm = MagicMock()
    ccxt_async_module.okx = MagicMock()
    sys.modules["ccxt.async_support"] = ccxt_async_module
    # ccxt parent must also exist for the import to resolve.
    if "ccxt" not in sys.modules:
        sys.modules["ccxt"] = ModuleType("ccxt")

from bot.di.providers.exchanges import AsterV3ApiHolder  # noqa: E402
from bot.di.types import GatewayRegistry  # noqa: E402
from bot.domain.value_objects.symbol import Exchange  # noqa: E402
from bot.infrastructure.market_data.in_memory_symbol_filters import (  # noqa: E402
    InMemorySymbolFiltersProvider,
)
from bot.infrastructure.market_data.symbol_filters_bootstrap import (  # noqa: E402
    SymbolFiltersBootstrap,
)


def _bootstrap(
    *,
    filters_provider: InMemorySymbolFiltersProvider,
    registry: GatewayRegistry,
    exchanges: list[Exchange],
    aster_api: object | None = None,
) -> SymbolFiltersBootstrap:
    """Helper: build a bootstrap with optional aster api in the holder."""
    return SymbolFiltersBootstrap(
        filters_provider=filters_provider,
        gateway_registry=registry,
        all_exchanges=exchanges,
        aster_api_holder=AsterV3ApiHolder(api=aster_api),  # type: ignore[arg-type]
    )


@pytest.fixture
def filters_provider() -> InMemorySymbolFiltersProvider:
    return InMemorySymbolFiltersProvider()


class TestBootstrapAsterPath:
    @pytest.mark.asyncio
    async def test_aster_uses_holder_api_and_calls_loader(
        self, filters_provider: InMemorySymbolFiltersProvider
    ) -> None:
        api = MagicMock(name="AsterV3Api")
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("aster")],
            aster_api=api,
        )

        with patch.object(bootstrap._aster_loader, "load", new=AsyncMock()) as mock_load:
            await bootstrap.bootstrap()

        mock_load.assert_awaited_once_with(api)

    @pytest.mark.asyncio
    async def test_aster_holder_none_logs_and_continues(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("aster")],
            aster_api=None,
        )

        with patch.object(bootstrap._aster_loader, "load", new=AsyncMock()) as mock_load:
            # Should not raise.
            await bootstrap.bootstrap()

        mock_load.assert_not_awaited()


class TestBootstrapCcxtPath:
    @pytest.mark.asyncio
    async def test_ccxt_creates_client_loads_and_retains(
        self, filters_provider: InMemorySymbolFiltersProvider
    ) -> None:
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("binance")],
        )

        # Mock the CCXT client factory.
        mock_client = MagicMock()
        mock_client.close = AsyncMock()

        with (
            patch("ccxt.async_support.binanceusdm", return_value=mock_client),
            patch.object(bootstrap._ccxt_loader, "load", new=AsyncMock()) as mock_load,
        ):
            await bootstrap.bootstrap()

        mock_load.assert_awaited_once_with(Exchange("binance"), mock_client)
        # Client retained for refresh and shutdown.
        assert mock_client in bootstrap._owned_ccxt_clients
        # Client not closed yet -- only at shutdown.
        mock_client.close.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ccxt_load_failure_closes_client_no_leak(
        self, filters_provider: InMemorySymbolFiltersProvider
    ) -> None:
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("binance")],
        )

        mock_client = MagicMock()
        mock_client.close = AsyncMock()

        with (
            patch("ccxt.async_support.binanceusdm", return_value=mock_client),
            patch.object(
                bootstrap._ccxt_loader,
                "load",
                new=AsyncMock(side_effect=RuntimeError("api down")),
            ),
        ):
            # bootstrap() catches and logs -- does not propagate.
            await bootstrap.bootstrap()

        # Client closed because load failed.
        mock_client.close.assert_awaited_once()
        # Client not retained.
        assert mock_client not in bootstrap._owned_ccxt_clients


class TestBootstrapUnknownExchange:
    @pytest.mark.asyncio
    async def test_unknown_exchange_skipped_others_proceed(
        self, filters_provider: InMemorySymbolFiltersProvider
    ) -> None:
        api = MagicMock(name="AsterV3Api")
        # An exchange with no filter-loader mapping (not aster, not in
        # `_CCXT_FILTER_IDS`) hits the "no loader mapping" skip.
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("bogus"), Exchange("aster")],
            aster_api=api,
        )

        with patch.object(bootstrap._aster_loader, "load", new=AsyncMock()) as mock_load:
            await bootstrap.bootstrap()

        # Aster still loaded despite the unknown exchange being skipped.
        mock_load.assert_awaited_once_with(api)


class TestBootstrapIdempotency:
    @pytest.mark.asyncio
    async def test_second_bootstrap_call_is_noop(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        api = MagicMock()
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[Exchange("aster")],
            aster_api=api,
        )

        with patch.object(bootstrap._aster_loader, "load", new=AsyncMock()) as mock_load:
            await bootstrap.bootstrap()
            await bootstrap.bootstrap()

        # Only one load() call -- second bootstrap() short-circuited.
        mock_load.assert_awaited_once()


class TestRefreshers:
    def test_refreshers_returns_both_loaders(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
        )
        refreshers = bootstrap.refreshers

        assert len(refreshers) == 2
        # Both must implement maybe_refresh()
        for r in refreshers:
            assert hasattr(r, "maybe_refresh")

    def test_refreshers_available_before_bootstrap(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        """TradingBot is constructed before bootstrap() in __main__, which means refreshers must be
        valid even pre-bootstrap.
        """
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
        )
        # No bootstrap() call.
        assert bootstrap.refreshers is not None
        assert len(bootstrap.refreshers) == 2


class TestClose:
    @pytest.mark.asyncio
    async def test_close_closes_all_retained_ccxt_clients(
        self, filters_provider: InMemorySymbolFiltersProvider
    ) -> None:
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
        )
        c1 = MagicMock()
        c1.close = AsyncMock()
        c2 = MagicMock()
        c2.close = AsyncMock()
        bootstrap._owned_ccxt_clients.extend([c1, c2])

        await bootstrap.close()

        c1.close.assert_awaited_once()
        c2.close.assert_awaited_once()
        assert bootstrap._owned_ccxt_clients == []

    @pytest.mark.asyncio
    async def test_close_tolerant_of_errors(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        """A hung client during shutdown should not block close of others."""
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
        )
        c1 = MagicMock()
        c1.close = AsyncMock(side_effect=ConnectionError("hung"))
        c2 = MagicMock()
        c2.close = AsyncMock()
        bootstrap._owned_ccxt_clients.extend([c1, c2])

        # Should not raise.
        await bootstrap.close()

        c1.close.assert_awaited_once()
        c2.close.assert_awaited_once()  # Second client still closed despite first's error.

    @pytest.mark.asyncio
    async def test_clients_close_together(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        """ccxt sleeps 0.25 s in every close(); one after another they took 11 s of the container's
        grace period.
        """
        bootstrap = _bootstrap(filters_provider=filters_provider, registry=GatewayRegistry({}), exchanges=[])
        all_closing = asyncio.Barrier(3)
        for _ in range(3):
            client = MagicMock()
            client.close = AsyncMock(side_effect=all_closing.wait)
            bootstrap._owned_ccxt_clients.append(client)

        # In turn, the first close would wait for the other two for ever.
        await asyncio.wait_for(bootstrap.close(), timeout=5)

    @pytest.mark.asyncio
    async def test_close_with_no_clients(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        """Aster-only deployment or pure dry-run: no CCXT clients owned. close() must still succeed."""
        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
        )
        # No clients added.
        await bootstrap.close()  # Should not raise.

    @pytest.mark.asyncio
    async def test_close_does_not_close_aster_api(self, filters_provider: InMemorySymbolFiltersProvider) -> None:
        """AsterV3Api lifecycle is owned by DI, not by bootstrap."""
        api = MagicMock(name="AsterV3Api")
        # Add a `close` that we'd assert not awaited
        api.close = AsyncMock()

        bootstrap = _bootstrap(
            filters_provider=filters_provider,
            registry=GatewayRegistry({}),
            exchanges=[],
            aster_api=api,
        )

        await bootstrap.close()

        api.close.assert_not_awaited()
