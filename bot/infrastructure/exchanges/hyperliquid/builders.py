"""Builder helpers for Hyperliquid components."""

from __future__ import annotations

from bot.infrastructure.exchanges.hyperliquid.api import HyperliquidApi
from bot.infrastructure.exchanges.hyperliquid.client import (
    HL_MAINNET_API_URL,
    HL_TESTNET_API_URL,
    HyperliquidClient,
)
from bot.infrastructure.exchanges.hyperliquid.gateway import HyperliquidGateway


def build_hyperliquid_api(  # pragma: no cover - live credential factory; exercised by DI/runtime
    *,
    master_address: str,
    agent_private_key: str,
    is_mainnet: bool = True,
) -> HyperliquidApi:
    """Construct a HyperliquidApi for trading from real credentials."""
    base_url = HL_MAINNET_API_URL if is_mainnet else HL_TESTNET_API_URL
    client = HyperliquidClient(base_url=base_url)
    return HyperliquidApi(
        client=client,
        master_address=master_address,
        agent_private_key=agent_private_key,
        is_mainnet=is_mainnet,
    )


def build_hyperliquid_gateway(  # pragma: no cover - DI convenience; exercised by runtime
    *,
    master_address: str,
    agent_private_key: str,
    is_mainnet: bool = True,
    unified_margin: bool = False,
) -> HyperliquidGateway:
    """Assemble client -> api -> gateway from credentials in one call."""
    api = build_hyperliquid_api(
        master_address=master_address,
        agent_private_key=agent_private_key,
        is_mainnet=is_mainnet,
    )
    return HyperliquidGateway(api, unified_margin=unified_margin)
