"""Dishka provider for treasury_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.treasury_view.infrastructure.treasury_reader import TreasuryReader


class TreasuryViewProvider(Provider):
    scope = Scope.APP

    @provide
    def treasury_reader(self, registry: BotEngineRegistry) -> TreasuryReader:
        return TreasuryReader(registry)
