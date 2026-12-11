"""Dishka provider for capital_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.capital_view.infrastructure.capital_reader import SimulatedCapitalReader


class CapitalViewProvider(Provider):
    scope = Scope.APP

    @provide
    def capital_reader(self, registry: BotEngineRegistry, settings: ApiSettings) -> SimulatedCapitalReader:
        return SimulatedCapitalReader(registry, {mode: cfg.config_path for mode, cfg in settings.bot_modes.items()})
