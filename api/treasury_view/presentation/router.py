"""Treasury endpoints: the money in motion and the capital at rest."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from api.treasury_view.infrastructure.treasury_reader import TreasuryReader
from api.treasury_view.presentation.dtos import (
    BalancesHistoryResponse,
    BalancesResponse,
    CapitalItem,
    FundingIntentItem,
    FundingIntentsResponse,
    TransferItem,
    TransfersResponse,
    VenueItem,
    VenuesResponse,
)


treasury_router = APIRouter(prefix="/api/v1/treasury", tags=["treasury"])

_DEFAULT_LOOKBACK_HOURS = 24 * 7
_MAX_HISTORY_HOURS = 24 * 31


def _require(reader: TreasuryReader) -> None:
    if not reader.available():
        raise HTTPException(status_code=503, detail="treasury is not configured on this API (no 'live' mode)")


@treasury_router.get("/transfers", response_model=TransfersResponse)
@inject
async def list_transfers(
    reader: FromDishka[TreasuryReader],
    hours: Annotated[int, Query(ge=1, le=24 * 365)] = _DEFAULT_LOOKBACK_HOURS,
    state: Annotated[str | None, Query(description="Ledger state filter, e.g. settled / in_flight / released")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> TransfersResponse:
    _require(reader)
    since = datetime.now(UTC) - timedelta(hours=hours)
    views = await reader.list_transfers(since=since, state=state, limit=limit)
    return TransfersResponse(items=[TransferItem.from_view(v) for v in views])


@treasury_router.get("/intents", response_model=FundingIntentsResponse)
@inject
async def list_intents(
    reader: FromDishka[TreasuryReader],
    hours: Annotated[int, Query(ge=1, le=24 * 365)] = _DEFAULT_LOOKBACK_HOURS,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> FundingIntentsResponse:
    _require(reader)
    since = datetime.now(UTC) - timedelta(hours=hours)
    views = await reader.list_intents(since=since, status=status, limit=limit)
    return FundingIntentsResponse(items=[FundingIntentItem.from_view(v) for v in views])


@treasury_router.get("/balances", response_model=BalancesResponse)
@inject
async def latest_balances(reader: FromDishka[TreasuryReader]) -> BalancesResponse:
    """Latest capital snapshot per venue+currency."""
    _require(reader)
    return BalancesResponse.from_views(await reader.latest_capital())


@treasury_router.get("/balances/history", response_model=BalancesHistoryResponse)
@inject
async def balances_history(
    reader: FromDishka[TreasuryReader],
    hours: Annotated[int, Query(ge=1, le=_MAX_HISTORY_HOURS)] = 24,
    venue: Annotated[str | None, Query()] = None,
) -> BalancesHistoryResponse:
    _require(reader)
    since = datetime.now(UTC) - timedelta(hours=hours)
    views = await reader.capital_history(since=since, venue=venue)
    return BalancesHistoryResponse(items=[CapitalItem.from_view(v) for v in views])


@treasury_router.get("/venues", response_model=VenuesResponse)
@inject
async def venue_dictionary(reader: FromDishka[TreasuryReader]) -> VenuesResponse:
    """Display dictionary: canonical venue ids -> human names."""
    _require(reader)
    views = await reader.venue_dictionary()
    return VenuesResponse(items=[VenueItem.from_view(v) for v in views])
