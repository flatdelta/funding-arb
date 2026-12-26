"""SymbolFiltersBootstrap -- owns the lifecycle of symbol-filter loading."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence, Sized
from typing import TYPE_CHECKING, Any, cast

import structlog

from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.di.types import GatewayRegistry
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    FilterBootstrapContext,
)
from bot.infrastructure.exchanges.profiles import try_profile_for
from bot.infrastructure.market_data.market_stability import MarketListStabilityRegistry
from bot.infrastructure.market_data.symbol_filters_loaders import (
    AsterSymbolFiltersLoader,
    CcxtSymbolFiltersLoader,
    CrossVenueGates,
)


if TYPE_CHECKING:
    from bot.di.providers.exchanges import AsterV3ApiHolder
    from bot.presentation.bot import SupportsMaybeRefresh


logger = structlog.get_logger("bot.bootstrap.symbol_filters")


class SymbolFiltersBootstrap:
    """Owns initial load + lifecycle of symbol-filter loaders."""

    def __init__(
        self,
        *,
        filters_provider: SymbolFiltersProvider,
        gateway_registry: GatewayRegistry,
        all_exchanges: Sequence[Exchange],
        aster_api_holder: AsterV3ApiHolder,
    ) -> None:
        self._provider = filters_provider
        self._registry = gateway_registry
        self._exchanges = list(all_exchanges)
        self._aster_api_holder = aster_api_holder
        # Loaders are created up-front. Both are stateless until first load()
        # -- instantiating them now is harmless and means `refreshers` returns
        # valid objects even before bootstrap(). one gates object for every
        # loader: a cross-venue rule reloads once and applies everywhere in the
        # same pass, instead of one blacklist copy per loader with independent
        # mtime checks.
        gates = CrossVenueGates()
        self.stability = MarketListStabilityRegistry()
        self._aster_loader = AsterSymbolFiltersLoader(filters_provider, gates=gates, stability=self.stability)
        self._ccxt_loader = CcxtSymbolFiltersLoader(filters_provider, gates=gates, stability=self.stability)
        # CCXT clients owned by this service. Populated by bootstrap() and
        # closed by close().
        self._owned_ccxt_clients: list[Any] = []
        self._bootstrapped = False

    # ___ Public surface ____________________________________________

    async def bootstrap(self) -> None:
        """Perform the initial filter load for every configured exchange."""
        if self._bootstrapped:
            logger.debug("bootstrap_already_run_skipping")
            return

        for exch in self._exchanges:
            await self._bootstrap_exchange(exch)

        self._bootstrapped = True
        # SymbolFiltersProvider Protocol doesn't declare __len__ but the
        # InMemory implementation does. Cast for mypy; runtime hasattr() guards
        # against any future provider that doesn't.
        provider_len = len(cast("Sized", self._provider)) if hasattr(self._provider, "__len__") else -1
        logger.info("symbol_filters_ready", total_loaded=provider_len)

    @property
    def refreshers(self) -> list[SupportsMaybeRefresh]:
        """The two loaders, suitable for TradingBot's periodic refresh."""
        return [self._ccxt_loader, self._aster_loader]

    async def close(self) -> None:
        """Close all clients owned by this service."""
        # Each close() sleeps 0.25 s inside ccxt, so not one after another.
        outcomes = await asyncio.gather(
            *(client.close() for client in self._owned_ccxt_clients), return_exceptions=True
        )
        for exc in outcomes:
            if isinstance(exc, Exception):
                logger.warning(
                    "ccxt_filter_client_close_failed",
                    exc_type=type(exc).__name__,
                    error=repr(exc)[:200],
                )
        self._owned_ccxt_clients.clear()

    # ___ Per-exchange dispatch _____________________________________

    async def _bootstrap_exchange(self, exch: Exchange) -> None:
        exch_str = str(exch)
        profile = try_profile_for(exch)
        if profile is None:
            logger.warning(
                "symbol_filters_skipped",
                exchange=exch_str,
                reason="no profile registered for exchange",
            )
            return

        ctx = FilterBootstrapContext(
            exchange=exch,
            aster_api=self._aster_api_holder.api,
            aster_loader=self._aster_loader,
            ccxt_loader=self._ccxt_loader,
        )
        try:
            owned = await cast("BaseExchangeBehaviour", profile).bootstrap_symbol_filters(ctx)
        except Exception as exc:
            logger.warning(
                "symbol_filters_load_failed",
                exchange=exch_str,
                exc_type=type(exc).__name__,
                error=repr(exc)[:200],
            )
            return
        if owned is not None:
            self._owned_ccxt_clients.append(owned)
