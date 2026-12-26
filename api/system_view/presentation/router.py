"""Two routers because the four endpoints split cleanly along the mode axis."""

from __future__ import annotations

from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query

from api.api_platform.application.errors import ValidationFailedError
from api.api_platform.presentation.mode_resolver import resolve_bot_mode
from api.system_view.application.interactors.system_queries import (
    GetBotHeartbeatInteractor,
    GetConfigSnapshotInteractor,
    GetDaemonHealthInteractor,
    GetEntryScanInteractor,
    GetFreshnessInteractor,
    GetGateStateInteractor,
)
from api.system_view.infrastructure.path_registry import (
    BotConfigPathRegistry,
    BotGateStatePathRegistry,
    BotHeartbeatPathRegistry,
)
from api.system_view.presentation.dtos import (
    BotHealthResponse,
    ConfigSnapshotResponse,
    EntryScanResponse,
    FreshnessItem,
    FreshnessResponse,
    GateStateResponse,
    HeartbeatResponse,
)


# Daemon-level - one heartbeat / freshness snapshot for the whole API instance.
system_global_router = APIRouter(prefix="/api/v1", tags=["system"])

# Per-bot-mode - config + gate state are scoped to a single running bot.
system_bot_router = APIRouter(prefix="/api/v1/bots/{mode}", tags=["system"])


_VALID_ERRORS_WINDOWS = ("1h", "4h", "24h", "7d")


@system_global_router.get("/health/daemon", response_model=HeartbeatResponse)
@inject
async def get_daemon_health(
    interactor: FromDishka[GetDaemonHealthInteractor],
    errors_window: Annotated[
        str,
        Query(
            description=(
                "Window for the per-source error aggregation. One of "
                "'1h' / '4h' / '24h' / '7d'. Defaults to '1h' so the "
                "back-compat ``errors_last_hour`` field stays meaningful."
            ),
        ),
    ] = "1h",
) -> HeartbeatResponse:
    if errors_window not in _VALID_ERRORS_WINDOWS:
        raise ValidationFailedError(f"errors_window must be one of: {list(_VALID_ERRORS_WINDOWS)}")
    return HeartbeatResponse.from_view(interactor.execute(), errors_window=errors_window)


@system_global_router.get("/health/freshness", response_model=FreshnessResponse)
@inject
async def get_freshness(
    interactor: FromDishka[GetFreshnessInteractor],
) -> FreshnessResponse:
    reports = interactor.execute()
    return FreshnessResponse(items=[FreshnessItem.from_report(r) for r in reports])


@system_bot_router.get("/config", response_model=ConfigSnapshotResponse)
@inject
async def get_bot_config(
    mode: str,
    interactor: FromDishka[GetConfigSnapshotInteractor],
    registry: FromDishka[BotConfigPathRegistry],
) -> ConfigSnapshotResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    return ConfigSnapshotResponse.from_view(interactor.execute(bot_mode))


@system_bot_router.get("/gates", response_model=GateStateResponse)
@inject
async def get_bot_gates(
    mode: str,
    interactor: FromDishka[GetGateStateInteractor],
    registry: FromDishka[BotGateStatePathRegistry],
) -> GateStateResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    return GateStateResponse.from_view(interactor.execute(bot_mode))


@system_bot_router.get("/entry-scan", response_model=EntryScanResponse)
@inject
async def get_entry_scan(
    mode: str,
    interactor: FromDishka[GetEntryScanInteractor],
    registry: FromDishka[BotGateStatePathRegistry],
) -> EntryScanResponse:
    """What the last scan left out, and what stopped the candidates it kept."""
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    return EntryScanResponse.from_snapshot(interactor.execute(bot_mode))


@system_bot_router.get("/health", response_model=BotHealthResponse)
@inject
async def get_bot_health(
    mode: str,
    interactor: FromDishka[GetBotHeartbeatInteractor],
    registry: FromDishka[BotHeartbeatPathRegistry],
) -> BotHealthResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    return BotHealthResponse.from_view(interactor.execute(bot_mode))
