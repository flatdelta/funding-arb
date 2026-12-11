"""Low-level HTTP client for Aster V3 futures API."""

from __future__ import annotations

import urllib.parse
from typing import Any

import aiohttp
import orjson

from bot.infrastructure.exchanges.aster_v3.signer import AsterV3Signer


# Aster API base URLs. Path suffix `/fapi` is included so endpoints can use
# bare paths like `/v3/order` without each method remembering the prefix.
MAINNET_BASE_URL = "https://fapi.asterdex.com/fapi"
TESTNET_BASE_URL = "https://fapi.asterdex-testnet.com/fapi"


class AsterAPIError(Exception):
    """Raised when Aster returns a business-level error (negative code)."""

    # Duck-typed marker read by the application layer, which cannot import
    # infrastructure.
    is_credential_rejection = False

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Aster error {code}: {message}")
        self.code = code
        self.message = message


class AsterCredentialError(AsterAPIError):
    """The venue refuses our credential - not a transient failure."""

    is_credential_rejection = True


# (code, required substring in the message | None)
_CREDENTIAL_REJECTIONS: tuple[tuple[int, str | None], ...] = (
    (-1000, "no agent found"),
    (-2014, None),  # API-key format invalid
    (-2015, None),  # Invalid API-key, IP, or permissions for action
)


def _credential_rejected(code: int, message: str) -> bool:
    lowered = message.lower()
    return any(code == c and (needle is None or needle in lowered) for c, needle in _CREDENTIAL_REJECTIONS)


class AsterHTTPError(Exception):
    """Raised on HTTP-level failures (non-2xx status without a parseable JSON error body). Typical
    cases: 403 IP-blocked, 429 rate-limited, 418 IP-banned after repeated 429s, 5xx server-side
    issue.
    """

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Aster HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


class AsterV3Client:
    """Thin async HTTP wrapper around Aster V3 REST endpoints."""

    def __init__(
        self,
        signer: AsterV3Signer,
        *,
        base_url: str = TESTNET_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        timeout_sec: float = 10.0,
    ) -> None:
        self._signer = signer
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        # `_owns_session` tracks whether we created the session ourselves vs.
        # received it from outside. We only close sessions we own - closing a
        # session passed in by a caller would break their code.
        self._owns_session = session is None
        self._session = session or aiohttp.ClientSession(timeout=self._timeout)

    async def close(self) -> None:
        """Release the aiohttp session if we created it. Idempotent."""
        if self._owns_session and not self._session.closed:  # pragma: no cover - lifecycle guard
            await self._session.close()

    async def __aenter__(self) -> AsterV3Client:  # pragma: no cover - context-manager protocol
        return self

    async def __aexit__(self, *exc_info: object) -> None:  # pragma: no cover - context-manager protocol
        await self.close()

    # Public (unsigned) endpoints

    async def public_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a public endpoint that doesn't require authentication."""
        params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        url = f"{self._base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params, safe='')}"
        return await self._request("GET", url, body=None)

    # Private (signed) endpoints

    async def signed_post(self, path: str, params: dict[str, Any]) -> Any:
        """POST to a signed endpoint. Signed params go in the request body as form-urlencoded."""
        return await self._signed_request("POST", path, params)

    async def signed_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a signed endpoint. Signed params go as query string."""
        return await self._signed_request("GET", path, params or {})

    async def signed_delete(self, path: str, params: dict[str, Any]) -> Any:
        """DELETE a signed endpoint. Used for order cancellation."""
        return await self._signed_request("DELETE", path, params)

    async def signed_put(
        self, path: str, params: dict[str, Any]
    ) -> Any:  # pragma: no cover - signed-PUT not used by bot today
        """PUT a signed endpoint. Used for order modification."""
        return await self._signed_request("PUT", path, params)

    # Private request machinery

    async def _signed_request(self, method: str, path: str, params: dict[str, Any]) -> Any:
        """Shared code for all signed methods. Signer adds user/signer/nonce/ signature fields to
        params; we URL-encode via the signer's helper (which handles batchOrders quote-escaping
        quirk) and dispatch.
        """
        # Strip None-valued params before signing so server sees what signer
        # saw. Otherwise a trailing "stopPrice=None" would make signature
        # mismatch even though business logic intended to drop that field.
        clean_params = {k: v for k, v in params.items() if v is not None}
        signed = self._signer.sign(clean_params)
        encoded = AsterV3Signer.url_encoded_query_string(signed)

        url = f"{self._base_url}{path}"
        if method in ("GET", "DELETE"):
            url = f"{url}?{encoded}"
            body: str | None = None
        else:
            body = encoded

        return await self._request(method, url, body=body)

    async def _request(self, method: str, url: str, *, body: str | None) -> Any:
        """Execute HTTP request and handle response. This is the one place where transport errors get
        normalized into our exception hierarchy.
        """
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "funding-arb/1.0",
        }
        async with self._session.request(method, url, data=body, headers=headers) as resp:
            text = await resp.text()

            # Try to parse JSON first. Aster returns JSON errors with 4xx
            # status codes, so we want to extract the structured error before
            # giving up and throwing AsterHTTPError.
            try:
                data = orjson.loads(text) if text else {}
            except orjson.JSONDecodeError:
                raise AsterHTTPError(resp.status, text) from None

            # Business-level error: JSON body with negative code field. Aster
            # uses the Binance convention of negative codes for errors, zero or
            # positive for success metadata.
            if isinstance(data, dict):
                code = data.get("code")
                if code is not None and isinstance(code, int) and code < 0:
                    msg = str(data.get("msg", ""))
                    if _credential_rejected(code, msg):
                        raise AsterCredentialError(code, msg)
                    raise AsterAPIError(code, msg)

            if resp.status >= 400:  # pragma: no cover - WAF/gateway non-JSON error path
                raise AsterHTTPError(resp.status, text)

            return data
