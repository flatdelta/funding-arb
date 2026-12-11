"""Builder helpers for AsterV3 components -- factored out so the API can be constructed once and shared
across multiple consumers (gateway + symbol filter loader).
"""

from __future__ import annotations

from bot.infrastructure.exchanges.aster_v3.api import AsterV3Api
from bot.infrastructure.exchanges.aster_v3.client import (
    MAINNET_BASE_URL,
    TESTNET_BASE_URL,
    AsterV3Client,
)
from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway
from bot.infrastructure.exchanges.aster_v3.signer import (
    TESTNET_CHAIN_ID,
    AgentCredentials,
    AsterV3Signer,
)


# Dummy credentials used only for DRY_RUN api construction. AgentCredentials
# validates format (0x-prefix, length) but does not validate that the addresses
# are real or correspond to the private key.
_DUMMY_USER_ADDRESS = "0x" + "0" * 40
_DUMMY_SIGNER_ADDRESS = "0x" + "0" * 40
_DUMMY_PRIVATE_KEY = "0x" + "0" * 64  # pragma: allowlist secret


def build_aster_v3_api(  # pragma: no cover - live credential factory; exercised by DI/runtime, not unit tests
    *,
    user_address: str,
    signer_address: str,
    private_key: str,
    base_url: str = TESTNET_BASE_URL,
    chain_id: int = TESTNET_CHAIN_ID,
) -> AsterV3Api:
    """Construct an AsterV3Api from real credentials."""
    credentials = AgentCredentials(
        user_address=user_address,
        signer_address=signer_address,
        private_key=private_key,  # pragma: allowlist secret
    )
    signer = AsterV3Signer(credentials, chain_id=chain_id)
    client = AsterV3Client(signer, base_url=base_url)
    return AsterV3Api(client)


def build_dry_run_aster_v3_api() -> AsterV3Api:
    """Construct an AsterV3Api suitable only for public_get endpoints."""
    credentials = AgentCredentials(
        user_address=_DUMMY_USER_ADDRESS,
        signer_address=_DUMMY_SIGNER_ADDRESS,
        private_key=_DUMMY_PRIVATE_KEY,  # pragma: allowlist secret
    )
    # chain_id arbitrary -- only used inside sign() which we never call. Pass 1
    # (Ethereum mainnet) as the most boring value imaginable.
    signer = AsterV3Signer(credentials, chain_id=1)
    client = AsterV3Client(signer, base_url=MAINNET_BASE_URL)
    return AsterV3Api(client)


def wrap_aster_v3_api_in_gateway(api: AsterV3Api) -> AsterV3Gateway:  # pragma: no cover - DI wiring helper
    """Wrap an existing AsterV3Api instance in the gateway."""
    return AsterV3Gateway(api)


async def close_aster_v3_api(api: AsterV3Api) -> None:  # pragma: no cover - shutdown hook called by DI lifecycle
    """Best-effort close of the underlying HTTP client."""
    # AsterV3Api stores its client as `_c`. Reaching for it here is acceptable
    # because this module is part of the aster_v3 package and owns the
    # lifecycle abstraction.
    await api._c.close()
