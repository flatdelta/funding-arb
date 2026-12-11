"""Aster V3 internal transfer: futures wallet <-> spot wallet."""

from __future__ import annotations

import time
import uuid
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.aster_v3.client import AsterV3Client


INTERNAL_TRANSFER_PATH = "/v3/asset/wallet/transfer"

KIND_FUTURE_TO_SPOT = "FUTURE_SPOT"
KIND_SPOT_TO_FUTURE = "SPOT_FUTURE"


def _format_amount(value: float | str | int | Decimal) -> str:
    d = Decimal(str(value))
    text = format(d.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _generate_client_tran_id() -> str:
    """Idempotency token. Aster echoes it back; format is opaque."""
    return f"aster-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"


class AsterInternalTransferError(RuntimeError):
    """Raised when aster returns a non-SUCCESS status on transfer."""


class AsterInternalTransferClient:
    """Thin wrapper around POST /fapi/v3/asset/wallet/transfer."""

    def __init__(self, v3_client: AsterV3Client) -> None:
        self._v3 = v3_client

    async def transfer(
        self,
        *,
        asset: str,
        amount: float | str | int | Decimal,
        kind: str,
        client_tran_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a perp<->spot transfer; returns ``{tranId, status, clientTranId}``."""
        if kind not in (KIND_FUTURE_TO_SPOT, KIND_SPOT_TO_FUTURE):
            raise ValueError(f"invalid kindType {kind!r}; allowed: {KIND_FUTURE_TO_SPOT}, {KIND_SPOT_TO_FUTURE}")
        ctid = client_tran_id or _generate_client_tran_id()
        params = {
            "amount": _format_amount(amount),
            "asset": asset,
            "clientTranId": ctid,
            "kindType": kind,
        }
        response = await self._v3.signed_post(INTERNAL_TRANSFER_PATH, params)
        if not isinstance(response, dict):  # pragma: no cover - defensive
            raise AsterInternalTransferError(f"aster internal-transfer returned non-dict: {response!r}")
        status = str(response.get("status", "")).upper()
        if status != "SUCCESS":
            raise AsterInternalTransferError(f"aster internal-transfer status={status!r}, response={response!r}")
        return {
            "tranId": response.get("tranId"),
            "status": status,
            "clientTranId": ctid,
            "info": response,
        }

    async def future_to_spot(
        self,
        *,
        asset: str,
        amount: float | str | int | Decimal,
        client_tran_id: str | None = None,
    ) -> dict[str, Any]:
        """Move funds from perp wallet to spot wallet (the pre-withdraw hook)."""
        return await self.transfer(
            asset=asset,
            amount=amount,
            kind=KIND_FUTURE_TO_SPOT,
            client_tran_id=client_tran_id,
        )

    async def spot_to_future(
        self,
        *,
        asset: str,
        amount: float | str | int | Decimal,
        client_tran_id: str | None = None,
    ) -> dict[str, Any]:  # pragma: no cover - reverse direction not exercised by treasury yet
        """Move funds from spot wallet back to perp. Currently unused by treasury, kept for symmetry /
        future use.
        """
        return await self.transfer(
            asset=asset,
            amount=amount,
            kind=KIND_SPOT_TO_FUTURE,
            client_tran_id=client_tran_id,
        )
