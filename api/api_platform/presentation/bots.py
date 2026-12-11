"""``GET /api/v1/bots`` - list bot modes this API instance is configured to serve."""

from __future__ import annotations

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter
from pydantic import BaseModel

from api.api_platform.application.settings import ApiSettings


bots_router = APIRouter(prefix="/api/v1", tags=["bots"])


class BotsResponse(BaseModel):
    modes: list[str]


@bots_router.get("/bots", response_model=BotsResponse)
@inject
async def list_bot_modes(settings: FromDishka[ApiSettings]) -> BotsResponse:
    return BotsResponse(modes=sorted(settings.bot_modes))
