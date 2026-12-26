"""Local dashboard - ``python -m api.dashboard``."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog
import uvicorn
from dishka import Provider, make_async_container
from dishka.integrations.fastapi import FromDishka, inject, setup_dishka
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import Field, SecretStr
from sqlalchemy import text
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api.api_platform.application.di import ApiPlatformProvider
from api.api_platform.application.errors import ApiError
from api.api_platform.application.settings import ApiSettings, BotModeConfig
from api.api_platform.infrastructure.engine_config import read_engine_config
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.api_platform.infrastructure.logging import setup_logging
from api.api_platform.presentation.bots import bots_router
from api.api_platform.presentation.exception_handlers import register_exception_handlers
from api.api_platform.presentation.health import alive_router
from api.api_platform.presentation.mode_resolver import resolve_bot_mode
from api.capital_view.application.di import CapitalViewProvider
from api.capital_view.presentation.router import capital_router
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.presentation.router import spreads_router
from api.system_view.application.di import SystemViewProvider
from api.system_view.presentation.router import system_bot_router, system_global_router
from api.trading_view.application.di import TradingViewProvider
from api.trading_view.presentation.router import trading_router
from shared.simulated_orders import SIMULATED_ORDER_ID_PREFIX


log = structlog.get_logger()

WEB_ROOT = Path(__file__).parent / "web"
BOOK_ROUTERS: tuple[APIRouter, ...] = (trading_router, capital_router, system_bot_router)
_LOOPBACK_HOSTS = ["127.0.0.1", "localhost"]
_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
_DRY_RUN = "dry_run"
_REAL_ORDER_SQL = text("SELECT 1 FROM orders WHERE NOT starts_with(exchange_order_id, :prefix) LIMIT 1")


class RealBookRefusedError(ApiError):
    code = "real_orders"
    http_status = 403


class DashboardSettings(ApiSettings):
    """The API's settings, with the one engine taken from the variables it already has."""

    database_url: SecretStr | None = Field(default=None, validation_alias="DATABASE_URL")

    @property
    def bot_modes(self) -> dict[str, BotModeConfig]:
        if self.database_url is None or self.engine_config_path is None:
            return {}
        config = read_engine_config(self.engine_config_path)
        if str(config.get("trading_mode", "")).replace("-", "_") != _DRY_RUN:
            return {}
        return {
            _DRY_RUN: BotModeConfig(
                state_db_url=self.database_url.get_secret_value(),
                config_path=self.engine_config_path,
                gate_state_path=Path(str(config.get("gate_state_path", "data_ccxt/bot_gate_state_dry_run.json"))),
                bot_heartbeat_path=Path(str(config.get("bot_heartbeat_path", "data_ccxt/bot_heartbeat_dry_run.json"))),
            )
        }


@inject
async def _simulated_only(mode: str, registry: FromDishka[BotEngineRegistry]) -> None:
    """Asked on every request: a database can be repointed while this runs."""
    factory = registry.session_factory_for(resolve_bot_mode(mode, registry.known_modes()))
    async with factory() as session:
        if await session.scalar(_REAL_ORDER_SQL, {"prefix": SIMULATED_ORDER_ID_PREFIX}):
            raise RealBookRefusedError("this database holds orders from an exchange, and the dashboard has no login")


def assemble_app(settings: ApiSettings, *providers: Provider) -> FastAPI:
    """Market data, the state of the collector and the list of engines: what needs no permission to
    look at.
    """
    app = FastAPI(title="funding-arb dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    setup_dishka(
        container=make_async_container(
            ApiPlatformProvider(settings),
            FundingViewProvider(),
            TradingViewProvider(),
            CapitalViewProvider(),
            SystemViewProvider(),
            *providers,
        ),
        app=app,
    )
    register_exception_handlers(app)
    for router in (alive_router, spreads_router, system_global_router, bots_router):
        app.include_router(router)
    return app


def protect(app: FastAPI) -> None:
    """The checks that come before any other middleware, so call this last."""

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        response.headers.update(_SECURITY_HEADERS)
        return response

    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_LOOPBACK_HOSTS)


def create_dashboard_app(settings: ApiSettings) -> FastAPI:
    app = assemble_app(settings)
    for router in BOOK_ROUTERS:
        app.include_router(router, dependencies=[Depends(_simulated_only)])
    app.mount("/", StaticFiles(directory=WEB_ROOT, html=True))
    protect(app)
    return app


def main() -> None:
    # The settings class requires a token for the API's sake. Nothing here
    # checks one, so it gets a random value that is never shown.
    settings = DashboardSettings(bearer_token=SecretStr(secrets.token_hex(16)))
    setup_logging(level=settings.log_level)
    if settings.database_url is not None and not settings.bot_modes:
        log.warning("dashboard_book_off", reason="FUNDING_API_ENGINE_CONFIG_PATH does not name a dry_run config")
    uvicorn.run(create_dashboard_app(settings), host=settings.host, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
