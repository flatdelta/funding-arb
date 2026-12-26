"""Local dashboard - ``python -m api.dashboard``."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path

import uvicorn
from dishka import make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api.api_platform.application.di import ApiPlatformProvider
from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.logging import setup_logging
from api.api_platform.presentation.exception_handlers import register_exception_handlers
from api.api_platform.presentation.health import alive_router
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.presentation.router import spreads_router


_WEB_ROOT = Path(__file__).parent / "web"
_LOOPBACK_HOSTS = ["127.0.0.1", "localhost"]
_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def create_dashboard_app(settings: ApiSettings) -> FastAPI:
    app = FastAPI(title="funding-arb dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    setup_dishka(container=make_async_container(ApiPlatformProvider(settings), FundingViewProvider()), app=app)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        response.headers.update(_SECURITY_HEADERS)
        return response

    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_LOOPBACK_HOSTS)
    register_exception_handlers(app)
    app.include_router(alive_router)
    app.include_router(spreads_router)
    app.mount("/", StaticFiles(directory=_WEB_ROOT, html=True))
    return app


def main() -> None:
    # The settings class requires a token for the API's sake. Nothing here
    # checks one, so it gets a random value that is never shown.
    settings = ApiSettings(bearer_token=SecretStr(secrets.token_hex(16)))
    setup_logging(level=settings.log_level)
    uvicorn.run(create_dashboard_app(settings), host=settings.host, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
