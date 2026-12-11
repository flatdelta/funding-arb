"""ExchangeProvider -- builds the GatewayRegistry and the AsterV3Api holder."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import cast

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.fee_provider import FeeProvider
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.services.simulated_venue_capital import SimulatedVenueCapital
from bot.application.trading_mode import TradingMode
from bot.di.types import GatewayRegistry
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.clock.system_clock import SystemClock
from bot.infrastructure.config.loader import AppSettings
from bot.infrastructure.config.validator import validate_credentials
from bot.infrastructure.exchanges.aster_v3.api import AsterV3Api
from bot.infrastructure.exchanges.aster_v3.builders import (
    build_aster_v3_api,
    build_dry_run_aster_v3_api,
)
from bot.infrastructure.exchanges.aster_v3.client import (
    MAINNET_BASE_URL as ASTER_MAINNET_URL,
)
from bot.infrastructure.exchanges.aster_v3.client import (
    TESTNET_BASE_URL as ASTER_TESTNET_URL,
)
from bot.infrastructure.exchanges.aster_v3.signer import (
    MAINNET_CHAIN_ID as ASTER_MAINNET_CHAIN,
)
from bot.infrastructure.exchanges.aster_v3.signer import (
    TESTNET_CHAIN_ID as ASTER_TESTNET_CHAIN,
)
from bot.infrastructure.exchanges.ccxt_public_quote_source import CcxtPublicQuoteSource
from bot.infrastructure.exchanges.dry_run_gateway import DryRunExchangeGateway
from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    GatewayBuildContext,
)
from bot.infrastructure.exchanges.profiles import profile_for
from bot.infrastructure.exchanges.retrying_gateway import RetryingGateway
from bot.infrastructure.persistence.repositories.standalone_stores import (
    StandaloneSimulatedTransferStore,
    StandaloneVenueCashReader,
)
from bot.infrastructure.treasury.simulated_treasury import SimulatedTreasury, build_simulated_treasury


# Module-level constant so the AsterV3ApiHolder branch (which still owns
# `aster_v3_api_holder` provider) can use cheap identity comparison.
_ASTER = Exchange("aster")


@dataclass(frozen=True, slots=True)
class SimulatedCapitalHolder:
    """Dry_run's books and the simulated treasury that moves money between them. Both None outside
    dry_run, or when no seeds are configured (then the legacy fake balance stands).
    """

    capital: SimulatedVenueCapital | None = None
    treasury: SimulatedTreasury | None = None


@dataclass(frozen=True, slots=True)
class AsterV3ApiHolder:
    """Nullable wrapper around an AsterV3Api instance."""

    api: AsterV3Api | None


def _build_aster_api_for_mode(mode: TradingMode) -> AsterV3Api:
    """Build the appropriate AsterV3Api for the trading mode."""
    if mode is TradingMode.DRY_RUN:
        return build_dry_run_aster_v3_api()

    suffix = mode.credential_suffix  # "_TESTNET" for testnet, "" for live
    if mode is TradingMode.TESTNET:
        base_url, chain_id = ASTER_TESTNET_URL, ASTER_TESTNET_CHAIN
    else:  # LIVE
        base_url, chain_id = ASTER_MAINNET_URL, ASTER_MAINNET_CHAIN
    chain_id = int(os.environ.get("ASTER_CHAIN_ID", str(chain_id)))
    return build_aster_v3_api(
        user_address=os.environ[f"ASTER{suffix}_USER_ADDRESS"],
        signer_address=os.environ[f"ASTER{suffix}_AGENT_ADDRESS"],
        private_key=os.environ[f"ASTER{suffix}_AGENT_PRIVATE_KEY"],  # pragma: allowlist secret
        base_url=base_url,
        chain_id=chain_id,
    )


class ExchangeProvider(Provider):
    """Provides GatewayRegistry and AsterV3ApiHolder."""

    scope = Scope.APP

    @provide
    def aster_v3_api_holder(self, settings: AppSettings) -> AsterV3ApiHolder:
        """Build (or skip) the shared AsterV3Api."""
        if _ASTER not in settings.trading_dex:
            return AsterV3ApiHolder(api=None)
        # Trigger credential validation early for non-DRY_RUN to fail fast with
        # a clean error message rather than KeyError on env lookup.
        if settings.trading_mode is not TradingMode.DRY_RUN:
            validate_credentials(settings)
        api = _build_aster_api_for_mode(settings.trading_mode)
        return AsterV3ApiHolder(api=api)

    @provide
    def simulated_capital(
        self,
        settings: AppSettings,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> SimulatedCapitalHolder:
        """Books for dry_run, plus a treasury that plans with the production planner and settles in
        process. Opt-in per config: with no seeds every venue keeps reporting the legacy fake
        balance.
        """
        if settings.trading_mode is not TradingMode.DRY_RUN or not settings.dry_run_venue_balances:
            return SimulatedCapitalHolder()
        if settings.dry_run_capital_epoch is None:
            # Inventing one (say, "now") would silently change every balance on
            # every restart; a seed without its moment is not a seed.
            raise ValueError("dry_run_venue_balances requires dry_run_capital_epoch (ISO timestamp)")

        transfers = StandaloneSimulatedTransferStore(session_factory)
        capital = SimulatedVenueCapital(
            reader=StandaloneVenueCashReader(session_factory),
            seeds=settings.dry_run_venue_balances,
            epoch=settings.dry_run_capital_epoch,
            transfers=transfers,
        )
        treasury = build_simulated_treasury(
            capital=capital,
            transfers=transfers,
            clock=SystemClock(),
            routes_path=settings.treasury_routes_path,
            treasury_config_path=settings.treasury_policy_path,
            # The lender buffer is its own key; absent, it is the entry floor
            # as before. The idle buffer applies to venues with no leg.
            protected_buffer=(
                settings.treasury_protected_buffer_usd
                if settings.treasury_protected_buffer_usd is not None
                else (settings.min_free_equity or Decimal(0))
            ),
            idle_buffer=settings.treasury_idle_protected_buffer_usd,
            min_transfer_usd=settings.treasury_funding_amount_usd,
            currency_by_venue=dict(settings.treasury_funding_currency_by_venue),
            default_currency=settings.treasury_funding_currency,
        )
        return SimulatedCapitalHolder(capital=capital, treasury=treasury)

    @provide
    def gateways(
        self,
        settings: AppSettings,
        fees: FeeProvider,
        aster_holder: AsterV3ApiHolder,
        symbol_filters: SymbolFiltersProvider,
        simulated: SimulatedCapitalHolder,
    ) -> GatewayRegistry:
        # Credential gate -- fail FAST before instantiating any gateway or
        # establishing any network session. In DRY_RUN this is a no-op.
        validate_credentials(settings)

        registry: dict = {}
        all_exchanges = list(settings.trading_dex) + list(settings.trading_cex)
        capital = simulated.capital

        for exchange in all_exchanges:
            raw_gw: ExchangeGateway

            if settings.trading_mode is TradingMode.DRY_RUN:
                # DRY_RUN uniformly -- even Aster goes through DryRun here,
                # since there's nothing to sign and no real orders to send.
                # (The Aster api in the holder is used by the filter loader but
                # not by the gateway in DRY_RUN.)
                raw_gw = DryRunExchangeGateway(
                    exchange_name=exchange,
                    quote_source=CcxtPublicQuoteSource(exchange.name),
                    fee_provider=fees,
                    capital=capital,
                )
            else:
                profile = profile_for(exchange)
                # Behaviour-side coercion: profile_for returns the dataclass
                # instance which structurally implements ExchangeProfile.
                # build_real_gateway is defined on BaseExchangeBehaviour (the
                # dataclass parent), so cast for the type checker.
                ctx = GatewayBuildContext(
                    exchange=exchange,
                    mode=settings.trading_mode,
                    symbol_filters=symbol_filters,
                    aster_api=aster_holder.api,
                )
                raw_gw = cast("BaseExchangeBehaviour", profile).build_real_gateway(ctx)

            # All gateways -- including Aster V3 -- wrap in RetryingGateway for
            # transient-error handling. The wrapper doesn't care about the
            # underlying implementation; it just needs the Protocol surface.
            gw = RetryingGateway(
                delegate=raw_gw,
                max_retries=3,
                base_delay_sec=1.0,
                max_delay_sec=10.0,
                max_consecutive_failures=10,
                circuit_open_seconds=60.0,
            )
            registry[exchange] = gw

        return GatewayRegistry(registry)
