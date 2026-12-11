"""We mock the aiohttp session with a hand-rolled fake that captures request arguments and returns
canned responses.
"""

from __future__ import annotations

from typing import Any

import pytest

from bot.infrastructure.exchanges.aster_v3.client import (
    TESTNET_BASE_URL,
    AsterAPIError,
    AsterCredentialError,
    AsterHTTPError,
    AsterV3Client,
)
from bot.infrastructure.exchanges.aster_v3.signer import (
    TESTNET_CHAIN_ID,
    AgentCredentials,
    AsterV3Signer,
)


# Fake aiohttp session for tests


class FakeResponse:
    """Context-managed stand-in for aiohttp.ClientResponse."""

    def __init__(self, text: str, status: int = 200) -> None:
        self._text = text
        self.status = status

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        pass


class FakeSession:
    """Minimal stand-in for aiohttp.ClientSession."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)  # popped one per request
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        *,
        data: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> FakeResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "data": data,
                "headers": headers,
            }
        )
        if not self._responses:
            raise RuntimeError("test ran out of canned responses")
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True


_TEST_CREDS = AgentCredentials(
    user_address="0xF501D63AF42Ac9527A3a476eF3ede344C020bA3C",
    signer_address="0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
    private_key="0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",  # pragma: allowlist secret
)


def _signer() -> AsterV3Signer:
    return AsterV3Signer(_TEST_CREDS, chain_id=TESTNET_CHAIN_ID)


def _client(responses: list[FakeResponse]) -> tuple[AsterV3Client, FakeSession]:
    session = FakeSession(responses)
    client = AsterV3Client(_signer(), base_url=TESTNET_BASE_URL, session=session)
    return client, session


# Public (unsigned) requests


class TestPublicGet:
    @pytest.mark.asyncio
    async def test_returns_parsed_json(self) -> None:
        client, _ = _client([FakeResponse('{"serverTime": 1234567890}')])
        result = await client.public_get("/v3/time")
        assert result == {"serverTime": 1234567890}
        await client.close()

    @pytest.mark.asyncio
    async def test_appends_query_string(self) -> None:
        client, session = _client([FakeResponse('{"symbol":"BTCUSDT","price":"60000"}')])
        await client.public_get("/v3/ticker/price", {"symbol": "BTCUSDT"})
        req = session.requests[0]
        assert req["method"] == "GET"
        # Query string appended to URL; body is None for GET
        assert "symbol=BTCUSDT" in req["url"]
        assert req["data"] is None
        await client.close()

    @pytest.mark.asyncio
    async def test_drops_none_params(self) -> None:
        client, session = _client([FakeResponse("[]")])
        await client.public_get("/v3/fundingRate", {"symbol": None, "limit": 10})
        req = session.requests[0]
        # None param dropped; only limit encoded
        assert "symbol=" not in req["url"]
        assert "limit=10" in req["url"]
        await client.close()


# Signed (authenticated) requests


class TestSignedRequests:
    @pytest.mark.asyncio
    async def test_post_puts_signed_body(self) -> None:
        client, session = _client([FakeResponse('{"orderId":123,"status":"NEW"}')])
        await client.signed_post(
            "/v3/order",
            {"symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "quantity": "0.01", "price": "50000"},
        )
        req = session.requests[0]
        assert req["method"] == "POST"
        assert req["data"] is not None
        # Signed params must include auth fields
        for field in ("symbol=BTCUSDT", "user=", "signer=", "nonce=", "signature="):
            assert field in req["data"]
        # URL stays clean (no query string for POST)
        assert "?" not in req["url"]
        await client.close()

    @pytest.mark.asyncio
    async def test_get_puts_signed_query(self) -> None:
        client, session = _client([FakeResponse("[]")])
        await client.signed_get("/v3/balance")
        req = session.requests[0]
        assert req["method"] == "GET"
        assert req["data"] is None
        # Signature appears in query string
        assert "signature=" in req["url"]
        await client.close()

    @pytest.mark.asyncio
    async def test_delete_encodes_as_query(self) -> None:
        client, session = _client([FakeResponse('{"status":"CANCELED"}')])
        await client.signed_delete("/v3/order", {"symbol": "BTCUSDT", "orderId": 12345})
        req = session.requests[0]
        assert req["method"] == "DELETE"
        assert "orderId=12345" in req["url"]
        assert "signature=" in req["url"]
        await client.close()


# Error handling


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_negative_code_raises_aster_api_error(self) -> None:
        # Aster's convention: business errors are JSON with negative code,
        # often returned with HTTP 400 but sometimes 200.
        client, _ = _client(
            [
                FakeResponse(
                    '{"code":-1121,"msg":"Invalid symbol."}',
                    status=400,
                )
            ]
        )
        with pytest.raises(AsterAPIError) as exc_info:
            await client.public_get("/v3/ticker/price", {"symbol": "XXXUSDT"})
        assert exc_info.value.code == -1121
        assert "Invalid symbol" in exc_info.value.message
        await client.close()

    @pytest.mark.asyncio
    async def test_expired_agent_is_a_credential_error_not_a_generic_one(self) -> None:
        client, _ = _client([FakeResponse('{"code":-1000,"msg":"No agent found"}', status=400)])

        with pytest.raises(AsterCredentialError) as exc_info:
            await client.public_get("/v3/balance", {})

        assert exc_info.value.code == -1000
        assert exc_info.value.is_credential_rejection is True
        assert isinstance(exc_info.value, AsterAPIError)  # callers catching the base still catch it
        await client.close()

    @pytest.mark.asyncio
    async def test_plain_minus_1000_is_not_read_as_a_credential_problem(self) -> None:
        """-1000 alone is the Binance-convention "unknown error" and says nothing about who we are."""
        client, _ = _client([FakeResponse('{"code":-1000,"msg":"An unknown error occurred"}', status=400)])

        with pytest.raises(AsterAPIError) as exc_info:
            await client.public_get("/v3/balance", {})

        assert not isinstance(exc_info.value, AsterCredentialError)
        assert exc_info.value.is_credential_rejection is False
        await client.close()

    @pytest.mark.parametrize("code", [-2014, -2015])
    @pytest.mark.asyncio
    async def test_key_format_and_permission_refusals_qualify_on_the_code(self, code: int) -> None:
        client, _ = _client(
            [FakeResponse(f'{{"code":{code},"msg":"Invalid API-key, IP, or permissions"}}', status=401)]
        )

        with pytest.raises(AsterCredentialError):
            await client.public_get("/v3/balance", {})

        await client.close()

    @pytest.mark.asyncio
    async def test_http_4xx_without_json_raises_http_error(self) -> None:
        # WAF / gateway errors come back as plain text, e.g. the "Host not in
        # allowlist" 403 seen from sandbox IPs during development.
        client, _ = _client([FakeResponse("Host not in allowlist", status=403)])
        with pytest.raises(AsterHTTPError) as exc_info:
            await client.public_get("/v3/time")
        assert exc_info.value.status == 403
        assert "Host not in allowlist" in exc_info.value.body
        await client.close()

    @pytest.mark.asyncio
    async def test_rate_limit_raises_http_error(self) -> None:
        # 429 typically has no JSON body - just a rate-limit warning.
        client, _ = _client([FakeResponse("Too Many Requests", status=429)])
        with pytest.raises(AsterHTTPError) as exc_info:
            await client.public_get("/v3/time")
        assert exc_info.value.status == 429
        await client.close()


# Lifecycle


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_close_is_idempotent(self) -> None:
        # Client that OWNS its session - pass session=None, client creates its
        # own aiohttp.ClientSession internally.
        client = AsterV3Client(_signer(), base_url=TESTNET_BASE_URL)
        await client.close()
        # Second close should not raise even though we already closed.
        await client.close()

    @pytest.mark.asyncio
    async def test_does_not_close_borrowed_session(self) -> None:
        # When session is passed in from outside, client does not close it -
        # that would break whoever owns the session.
        session = FakeSession([])
        client = AsterV3Client(
            _signer(),
            base_url=TESTNET_BASE_URL,
            session=session,
        )
        await client.close()
        assert session.closed is False
