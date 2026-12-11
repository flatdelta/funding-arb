"""Live composition: one bot gateway per venue from the trading env."""

from __future__ import annotations

import os
from typing import cast

import structlog

from guardian.application.settings import GuardianSettings
from guardian.infrastructure.bot_adapters import (
    ASTER_MAINNET_BASE_URL,
    ASTER_MAINNET_CHAIN_ID,
    BaseExchangeBehaviour,
    Exchange,
    ExchangeGateway,
    GatewayBuildContext,
    InMemorySymbolFiltersProvider,
    TradingMode,
    build_aster_v3_api,
    profile_for,
)


_log = structlog.get_logger("guardian.build")


def _aster_api() -> object | None:  # pragma: no cover - live credential factory
    if not os.environ.get("ASTER_USER_ADDRESS"):
        return None
    return build_aster_v3_api(
        user_address=os.environ["ASTER_USER_ADDRESS"],
        signer_address=os.environ["ASTER_AGENT_ADDRESS"],
        private_key=os.environ["ASTER_AGENT_PRIVATE_KEY"],
        base_url=ASTER_MAINNET_BASE_URL,
        chain_id=int(os.environ.get("ASTER_CHAIN_ID", str(ASTER_MAINNET_CHAIN_ID))),
    )


def build_gateways(settings: GuardianSettings) -> tuple[dict[str, ExchangeGateway], list[object]]:  # pragma: no cover
    """Gateways keyed by venue name, plus the objects to close on shutdown."""
    mode = TradingMode(settings.mode)
    filters = InMemorySymbolFiltersProvider()
    aster_api = _aster_api()
    gateways: dict[str, ExchangeGateway] = {}
    closers: list[object] = []
    for venue in settings.venues:
        exchange = Exchange(venue)
        try:
            profile = cast("BaseExchangeBehaviour", profile_for(exchange))
            ctx = GatewayBuildContext(
                exchange=exchange,
                mode=mode,
                symbol_filters=filters,
                aster_api=aster_api if venue == "aster" else None,  # type: ignore[arg-type]
            )
            gateway = profile.build_real_gateway(ctx)
        except Exception as exc:
            _log.error("guardian_gateway_not_built", venue=venue, error=f"{type(exc).__name__}: {exc}"[:200])
            continue
        gateways[venue] = gateway
        closers.append(gateway)
    if aster_api is not None:
        closers.append(aster_api)
    return gateways, closers
