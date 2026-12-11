"""Builder helpers for edgeX components."""

from __future__ import annotations

from bot.infrastructure.exchanges.edgex.gateway import EdgexGateway


EDGEX_MAINNET_BASE_URL = "https://edgex-prod-v2.edgex.exchange"
EDGEX_TESTNET_BASE_URL = "https://edgex-testnet-v2.edgex.exchange"


def build_edgex_gateway(  # pragma: no cover - live credential factory; exercised by DI/runtime
    *,
    account_id: int,
    api_key: str,
    api_passphrase: str,
    api_secret: str,
    trading_private_key: str,
    is_mainnet: bool = True,
    base_url: str | None = None,
) -> EdgexGateway:
    from edgex_sdk import Client

    resolved_base = base_url or (EDGEX_MAINNET_BASE_URL if is_mainnet else EDGEX_TESTNET_BASE_URL)
    sdk = Client(
        base_url=resolved_base,
        account_id=account_id,
        api_key=api_key,
        api_passphrase=api_passphrase,
        api_secret=api_secret,
        trading_private_key=trading_private_key,
    )
    return EdgexGateway(sdk)
