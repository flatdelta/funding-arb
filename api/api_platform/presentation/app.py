"""FastAPI app factory - composes settings, middleware, exception handlers, DI container, and
registered view-modules.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager

from dishka import Provider, make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware

from api.api_platform.application.di import ApiPlatformProvider
from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.bots import bots_router
from api.api_platform.presentation.exception_handlers import register_exception_handlers
from api.api_platform.presentation.health import alive_router
from api.api_platform.presentation.middleware.auth import BearerAuthMiddleware
from api.api_platform.presentation.middleware.request_id import RequestIdMiddleware
from api.api_platform.presentation.middleware.timing import TimingMiddleware


# A startup hook returns an optional shutdown coroutine that the lifespan will
# await on app shutdown (LIFO order). Registrars push hooks onto
# ``app.state.startup_hooks``; we don't expose this through the registrar
# return type to keep registrars sync (FastAPI calls them at app-build time,
# not at request time).
StartupHook = Callable[[], Awaitable[Callable[[], Awaitable[None]] | None]]


def create_app(
    settings: ApiSettings,
    view_registrars: Iterable[object] = (),
    extra_providers: Iterable[Provider] = (),
) -> FastAPI:
    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        hooks: list[StartupHook] = list(getattr(app.state, "startup_hooks", ()))
        shutdown_hooks: list[Callable[[], Awaitable[None]]] = []
        for hook in hooks:
            cleanup = await hook()
            if cleanup is not None:
                shutdown_hooks.append(cleanup)
        try:
            yield
        finally:
            for cleanup in reversed(shutdown_hooks):
                await cleanup()

    app = FastAPI(
        title="Funding Arb Dashboard API",
        version="1.0.0",
        docs_url="/api/v1/_docs",
        openapi_url="/api/v1/_openapi.json",
        lifespan=_lifespan,
    )

    container = make_async_container(
        ApiPlatformProvider(settings),
        *extra_providers,
    )
    setup_dishka(container=container, app=app)

    # Order matters: Starlette wraps last-added first. We want, outermost-in:
    #   gzip  ->  request-id  ->  timing  ->  CORS  ->  bearer-auth  ->  routes
    # So add bearer-auth first, then CORS, then timing, then request-id, then gzip.
    app.add_middleware(
        BearerAuthMiddleware,
        expected_token=settings.bearer_token.get_secret_value(),
    )
    cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_methods=["GET", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
            expose_headers=["X-Request-ID"],
            allow_credentials=False,
            max_age=600,
        )
    # Timing sits inside request-id so the per-request log captures the
    # X-Request-ID contextvar, and outside CORS/bearer-auth so the measurement
    # reflects total in-process service time. Compression overhead is
    # intentionally excluded - gzip is below in the stack.
    app.add_middleware(TimingMiddleware)
    app.add_middleware(RequestIdMiddleware)
    # The funding snapshot is ~380 KB of repetitive JSON - gzip drops it to ~30
    # KB. Outermost so the compressed bytes carry every header set by inner
    # middlewares (X-Request-ID, Server-Timing, CORS). minimum_size=500 is
    # Starlette's default and keeps tiny health/error bodies uncompressed.
    app.add_middleware(GZipMiddleware, minimum_size=500)

    register_exception_handlers(app)
    app.include_router(alive_router)
    app.include_router(bots_router)

    for registrar in view_registrars:
        registrar(app, container)  # type: ignore[operator]

    return app
