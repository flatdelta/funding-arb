"""Tests for HyperliquidClient - REST shape + error normalisation."""

from __future__ import annotations

from typing import Any

import orjson
import pytest

from bot.infrastructure.exchanges.hyperliquid.client import (
    HL_MAINNET_API_URL,
    HyperliquidAPIError,
    HyperliquidClient,
    HyperliquidHTTPError,
)


# Stub session


class _StubResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._raw = orjson.dumps(payload) if not isinstance(payload, str) else payload.encode()
        self.status = status

    async def __aenter__(self) -> _StubResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def text(self) -> str:
        return self._raw.decode()


class _StubSession:
    """Records POST calls + returns canned per-URL responses."""

    def __init__(self, responses: dict[str, tuple[Any, int]]) -> None:
        # responses: {path-suffix -> (payload, status)}.
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.closed = False

    def post(self, url: str, *, data: bytes, headers: dict[str, str]) -> _StubResponse:
        body = orjson.loads(data)
        self.calls.append((url, body, headers))
        for suffix, (payload, status) in self._responses.items():
            if url.endswith(suffix):
                return _StubResponse(payload, status=status)
        return _StubResponse({}, status=200)

    async def close(self) -> None:
        self.closed = True


# info endpoint


@pytest.mark.asyncio
async def test_info_posts_body_returns_response() -> None:
    """``info({type: ..., user: ...})`` -> POST /info -> JSON decoded."""
    expected_response = {"marginSummary": {"accountValue": "100.0"}}
    session = _StubSession({"/info": (expected_response, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    body = {"type": "clearinghouseState", "user": "0x" + "ab" * 20}
    result = await client.info(body)

    assert result == expected_response
    assert len(session.calls) == 1
    url, sent_body, headers = session.calls[0]
    assert url == HL_MAINNET_API_URL + "/info"
    assert sent_body == body
    assert headers["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_info_accepts_list_responses() -> None:
    """HL returns lists from endpoints like ``userFills`` / ``userNonFundingLedgerUpdates`` - client
    must not over-normalise to dict.
    """
    session = _StubSession({"/info": ([{"time": 1}, {"time": 2}], 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]
    result = await client.info({"type": "userFills", "user": "0x" + "ab" * 20})
    assert result == [{"time": 1}, {"time": 2}]


# exchange endpoint


@pytest.mark.asyncio
async def test_exchange_posts_signed_action() -> None:
    """``exchange()`` body: {action, nonce, signature} - vaultAddress and expiresAfter omitted when
    None (HL recomputes hash differently if either is sent as JSON null).
    """
    session = _StubSession({"/exchange": ({"status": "ok", "response": {"type": "default"}}, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    action = {"type": "cancel", "cancels": [{"a": 0, "o": 12345}]}
    sig = {"r": "0xaa", "s": "0xbb", "v": 27}
    result = await client.exchange(action=action, nonce=999, signature=sig)

    assert result["status"] == "ok"
    _, sent_body, _ = session.calls[0]
    assert sent_body == {"action": action, "nonce": 999, "signature": sig}
    assert "vaultAddress" not in sent_body
    assert "expiresAfter" not in sent_body


@pytest.mark.asyncio
async def test_exchange_forwards_vault_and_expires_when_set() -> None:
    """When vault_address / expires_after are set, they appear in the body - must match what signer
    used or HL's recompute diverges.
    """
    session = _StubSession({"/exchange": ({"status": "ok", "response": {}}, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    await client.exchange(
        action={"type": "order"},
        nonce=1,
        signature={"r": "0x0", "s": "0x0", "v": 27},
        vault_address="0x" + "cd" * 20,
        expires_after=1234567890,
    )
    _, sent_body, _ = session.calls[0]
    assert sent_body["vaultAddress"] == "0x" + "cd" * 20
    assert sent_body["expiresAfter"] == 1234567890


# error normalisation


@pytest.mark.asyncio
async def test_status_err_raises_hyperliquid_api_error() -> None:
    """HL returns HTTP 200 with ``{status:"err",response:<msg>}`` for auth + business failures."""
    session = _StubSession({"/exchange": ({"status": "err", "response": "Invalid signature"}, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    with pytest.raises(HyperliquidAPIError, match=r"'cancel': Invalid signature"):
        await client.exchange(
            action={"type": "cancel", "cancels": []},
            nonce=1,
            signature={"r": "0x0", "s": "0x0", "v": 27},
        )


@pytest.mark.asyncio
async def test_status_err_with_dict_response_serialised() -> None:
    """Some errors return a dict ``response`` (structured info)."""
    session = _StubSession({"/info": ({"status": "err", "response": {"code": 42, "msg": "bad query"}}, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    with pytest.raises(HyperliquidAPIError, match=r"bad query"):
        await client.info({"type": "garbage"})


@pytest.mark.asyncio
async def test_non_json_body_raises_http_error() -> None:
    """If HL returns HTML / plain-text (e.g. 502 from a proxy), we can't parse it - raise
    HyperliquidHTTPError with raw body so the operator sees what came through.
    """
    session = _StubSession({"/info": ("<html>502 bad gateway</html>", 502)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    with pytest.raises(HyperliquidHTTPError, match="HTTP 502"):
        await client.info({"type": "anything"})


@pytest.mark.asyncio
async def test_action_type_in_error_message() -> None:
    """The action's ``type`` (order / cancel / withdraw3 / ...) goes into the error prefix so log
    triage from message alone tells you which action class failed.
    """
    session = _StubSession({"/exchange": ({"status": "err", "response": "blah"}, 200)})
    client = HyperliquidClient(session=session)  # type: ignore[arg-type]

    with pytest.raises(HyperliquidAPIError) as exc_info:
        await client.exchange(
            action={"type": "withdraw3"},
            nonce=1,
            signature={"r": "0x0", "s": "0x0", "v": 27},
        )
    assert "'withdraw3'" in str(exc_info.value)
