"""Low-level HTTP client for Hyperliquid REST API."""

from __future__ import annotations

import socket
from typing import Any

import aiohttp
import orjson


# HL mainnet endpoints. Testnet is symmetric - swap the base URL once the bot
# supports per-env config (today we're mainnet-only).
HL_MAINNET_API_URL = "https://api.hyperliquid.xyz"
HL_TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"


class HyperliquidAPIError(Exception):
    """Top-level error from HL - ``status="err"`` response."""

    def __init__(self, message: str, *, action_type: str | None = None) -> None:
        prefix = f"hyperliquid {action_type!r}: " if action_type else "hyperliquid: "
        super().__init__(prefix + message)
        self.message = message
        self.action_type = action_type


class HyperliquidHTTPError(Exception):
    """HTTP-level failure (non-2xx without parseable JSON body)."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"hyperliquid HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


class HyperliquidClient:
    """Async REST client over HL's ``/info`` + ``/exchange`` endpoints."""

    def __init__(
        self,
        *,
        base_url: str = HL_MAINNET_API_URL,
        session: aiohttp.ClientSession | None = None,
        timeout_sec: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self._owns_session = session is None
        self._session = session or aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(family=socket.AF_INET, enable_cleanup_closed=True),
            timeout=self._timeout,
        )

    async def close(self) -> None:
        """Release the aiohttp session if owned. Idempotent."""
        if self._owns_session and not self._session.closed:  # pragma: no cover - lifecycle guard
            await self._session.close()

    async def __aenter__(self) -> HyperliquidClient:  # pragma: no cover - context-manager protocol
        return self

    async def __aexit__(self, *exc_info: object) -> None:  # pragma: no cover - context-manager protocol
        await self.close()

    # Info (read-only queries)
    async def info(self, body: dict[str, Any]) -> Any:
        """POST ``body`` to ``/info`` and return the decoded response."""
        return await self._post("/info", body, expect_action_type=None)

    # Exchange (signed actions)
    async def exchange(
        self,
        *,
        action: dict[str, Any],
        nonce: int,
        signature: dict[str, Any],
        vault_address: str | None = None,
        expires_after: int | None = None,
    ) -> Any:
        """POST a signed action to ``/exchange``."""
        body: dict[str, Any] = {
            "action": action,
            "nonce": nonce,
            "signature": signature,
        }
        if vault_address is not None:
            body["vaultAddress"] = vault_address
        if expires_after is not None:
            body["expiresAfter"] = expires_after
        return await self._post(
            "/exchange",
            body,
            expect_action_type=action.get("type"),
        )

    # Internal: shared POST + error normalisation
    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        expect_action_type: str | None,
    ) -> Any:
        url = f"{self._base_url}{path}"
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "funding-arb/1.0 hyperliquid",
        }
        async with self._session.post(url, data=orjson.dumps(body), headers=headers) as resp:
            text = await resp.text()
            try:
                data = orjson.loads(text) if text else None
            except orjson.JSONDecodeError:
                raise HyperliquidHTTPError(resp.status, text) from None

            # Business-level error envelope: {"status":"err","response":...}.
            # Exchange and info paths both use it for top-level rejections.
            if isinstance(data, dict):
                status = data.get("status")
                if status == "err":
                    response = data.get("response")
                    msg = response if isinstance(response, str) else orjson.dumps(response).decode()
                    raise HyperliquidAPIError(msg, action_type=expect_action_type)

            if resp.status >= 400:  # pragma: no cover - HL usually wraps errors in 200/err
                raise HyperliquidHTTPError(resp.status, text)

            return data
