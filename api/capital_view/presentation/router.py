"""Simulated capital and the movements between venues."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Path, Query

from api.api_platform.presentation.dtos import money
from api.capital_view.infrastructure.capital_reader import SimulatedCapitalReader
from api.capital_view.presentation.dtos import CapitalResponse, MovementItem, MovementsResponse


capital_router = APIRouter(prefix="/api/v1/bots/{mode}", tags=["capital"])

_DEFAULT_LOOKBACK_HOURS = 24 * 7


def _require(reader: SimulatedCapitalReader, mode: str) -> None:
    if not reader.available(mode):
        raise HTTPException(
            status_code=404,
            detail=f"{mode} keeps no simulated books (no dry_run_venue_balances); live capital is at /api/v1/treasury",
        )


@capital_router.get("/capital", response_model=CapitalResponse)
@inject
async def capital(
    reader: FromDishka[SimulatedCapitalReader],
    mode: Annotated[str, Path()],
) -> CapitalResponse:
    _require(reader, mode)
    return CapitalResponse.from_summary(await reader.capital(mode))


@capital_router.get("/movements", response_model=MovementsResponse)
@inject
async def movements(
    reader: FromDishka[SimulatedCapitalReader],
    mode: Annotated[str, Path()],
    hours: Annotated[int, Query(ge=1, le=24 * 365)] = _DEFAULT_LOOKBACK_HOURS,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> MovementsResponse:
    _require(reader, mode)
    views = await reader.movements(mode, since=datetime.now(UTC) - timedelta(hours=hours), limit=limit)
    return MovementsResponse(
        items=[MovementItem.from_view(v) for v in views],
        total_sent_usd=money(sum((v.sent for v in views), Decimal(0))),
        total_cost_usd=money(sum((v.cost for v in views), Decimal(0))),
    )
