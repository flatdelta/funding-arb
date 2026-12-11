"""TreasuryFundingSubmitter - bot adapter over treasury's funding-intent contract."""

from __future__ import annotations

from bot.application.ports.funding_submitter import FundingRequest
from treasury.contract import FundingIntent, FundingIntentSubmitter, FundingKind


class TreasuryFundingSubmitter:
    def __init__(self, client: FundingIntentSubmitter) -> None:
        self._client = client

    async def submit(self, request: FundingRequest) -> None:
        await self._client.submit(
            FundingIntent(
                idempotency_key=request.idempotency_key,
                dest_venue=request.dest_exchange.name.lower(),
                currency=request.currency,
                amount=request.amount,
                ref=request.ref,
                kind=FundingKind.ENTRY,
            )
        )
