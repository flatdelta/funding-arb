"""Tests for AsterInternalTransferClient - perp<->spot wallet transfer."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from bot.infrastructure.exchanges.aster_v3.internal_transfer import (
    INTERNAL_TRANSFER_PATH,
    KIND_FUTURE_TO_SPOT,
    KIND_SPOT_TO_FUTURE,
    AsterInternalTransferClient,
    AsterInternalTransferError,
    _format_amount,
    _generate_client_tran_id,
)


# amount formatting (must match aster's docs literal style)


@pytest.mark.parametrize(
    ("inp", "out"),
    [
        (10, "10"),
        (10.0, "10"),
        ("10.0", "10"),
        (0.1, "0.1"),
        ("0.10", "0.1"),
        ("0.100000", "0.1"),
        (5, "5"),
        ("31", "31"),
        (0, "0"),
    ],
)
def test_format_amount_matches_docs_style(inp: object, out: str) -> None:
    """Aster's docs example uses ``amount=31`` / ``fee=0.3`` - plain decimals, no trailing zeros."""
    assert _format_amount(inp) == out  # type: ignore[arg-type]


# client tran id (idempotency token)


def test_client_tran_id_format_and_uniqueness() -> None:
    a = _generate_client_tran_id()
    b = _generate_client_tran_id()
    assert a.startswith("aster-")
    assert b.startswith("aster-")
    assert a != b  # uuid suffix gives collision-free draws


# kindType validation


@pytest.mark.asyncio
async def test_transfer_rejects_invalid_kind() -> None:
    v3 = AsyncMock()
    client = AsterInternalTransferClient(v3)
    with pytest.raises(ValueError, match="invalid kindType"):
        await client.transfer(asset="USDT", amount=10, kind="WHATEVER")
    v3.signed_post.assert_not_called()


# happy path: perp -> spot


@pytest.mark.asyncio
async def test_future_to_spot_posts_correct_payload() -> None:
    """The 4 required fields go on the wire exactly as named in docs."""
    v3 = AsyncMock()
    v3.signed_post.return_value = {"tranId": 21841, "status": "SUCCESS"}
    client = AsterInternalTransferClient(v3)

    result = await client.future_to_spot(
        asset="USDT",
        amount=10.0,
        client_tran_id="aster-test-fixed-id",
    )

    v3.signed_post.assert_awaited_once()
    path, params = v3.signed_post.await_args.args
    assert path == INTERNAL_TRANSFER_PATH
    assert params == {
        "amount": "10",
        "asset": "USDT",
        "clientTranId": "aster-test-fixed-id",
        "kindType": KIND_FUTURE_TO_SPOT,
    }
    assert result["tranId"] == 21841
    assert result["status"] == "SUCCESS"
    assert result["clientTranId"] == "aster-test-fixed-id"


@pytest.mark.asyncio
async def test_spot_to_future_uses_reverse_kind() -> None:
    v3 = AsyncMock()
    v3.signed_post.return_value = {"tranId": 1, "status": "SUCCESS"}
    client = AsterInternalTransferClient(v3)

    await client.spot_to_future(asset="USDT", amount=5, client_tran_id="x")

    _, params = v3.signed_post.await_args.args
    assert params["kindType"] == KIND_SPOT_TO_FUTURE


# auto-generated clientTranId when caller omits one


@pytest.mark.asyncio
async def test_transfer_auto_generates_client_tran_id() -> None:
    v3 = AsyncMock()
    v3.signed_post.return_value = {"tranId": 1, "status": "SUCCESS"}
    client = AsterInternalTransferClient(v3)

    result = await client.future_to_spot(asset="USDT", amount=1)

    _, params = v3.signed_post.await_args.args
    assert params["clientTranId"].startswith("aster-")
    assert result["clientTranId"] == params["clientTranId"]


# failure handling


@pytest.mark.asyncio
async def test_transfer_raises_when_status_not_success() -> None:
    """Aster can return 200 with status != SUCCESS for queued/partial states."""
    v3 = AsyncMock()
    v3.signed_post.return_value = {"tranId": 99, "status": "PENDING"}
    client = AsterInternalTransferClient(v3)

    with pytest.raises(AsterInternalTransferError, match="PENDING"):
        await client.future_to_spot(asset="USDT", amount=1)


@pytest.mark.asyncio
async def test_transfer_raises_on_non_dict_response() -> None:
    v3 = AsyncMock()
    v3.signed_post.return_value = ["unexpected"]
    client = AsterInternalTransferClient(v3)

    with pytest.raises(AsterInternalTransferError, match="non-dict"):
        await client.future_to_spot(asset="USDT", amount=1)


# path constant guard


def test_endpoint_path_matches_spec() -> None:
    """Sanity check - if the docs path drifts, the constant should be updated in lockstep."""
    assert INTERNAL_TRANSFER_PATH == "/v3/asset/wallet/transfer"
