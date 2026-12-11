"""Dishka providers for api_platform - settings, logger, and other singletons."""

from __future__ import annotations

from collections.abc import AsyncIterator

import structlog
from dishka import Provider, Scope, provide
from structlog.stdlib import BoundLogger

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry


class ApiPlatformProvider(Provider):
    """APP-scoped: settings (singleton), structlog logger factory, and the per-mode DB engine registry
    every view module reads through.
    """

    scope = Scope.APP

    def __init__(self, settings: ApiSettings) -> None:
        super().__init__()
        self._settings = settings

    @provide
    def settings(self) -> ApiSettings:
        return self._settings

    @provide
    async def engine_registry(self, settings: ApiSettings) -> AsyncIterator[BotEngineRegistry]:
        registry = BotEngineRegistry({mode: cfg.state_db_url for mode, cfg in settings.bot_modes.items()})
        try:
            yield registry
        finally:
            await registry.aclose()

    @provide
    def logger(self) -> BoundLogger:  # pragma: no cover - DI wiring; structlog config tested in shared/
        logger: BoundLogger = structlog.get_logger()
        return logger
