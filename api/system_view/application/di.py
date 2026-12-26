"""Dishka providers for system_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.application.settings import ApiSettings
from api.system_view.application.interactors.system_queries import (
    GetBotHeartbeatInteractor,
    GetConfigSnapshotInteractor,
    GetDaemonHealthInteractor,
    GetEntryScanInteractor,
    GetFreshnessInteractor,
    GetGateStateInteractor,
)
from api.system_view.application.ports import (
    BotHeartbeatPort,
    ConfigSnapshotPort,
    EntryScanPort,
    FreshnessPort,
    GateStatePort,
    HeartbeatPort,
)
from api.system_view.infrastructure.bot_heartbeat_reader import BotHeartbeatReader
from api.system_view.infrastructure.config_reader import ConfigSnapshotReader
from api.system_view.infrastructure.entry_scan_reader import EntryScanReader
from api.system_view.infrastructure.freshness_calculator import FreshnessCalculator
from api.system_view.infrastructure.gate_state_reader import GateStateReader
from api.system_view.infrastructure.heartbeat_reader import HeartbeatReader
from api.system_view.infrastructure.path_registry import (
    BotConfigPathRegistry,
    BotGateStatePathRegistry,
    BotHeartbeatPathRegistry,
)
from shared.json_contracts import BOT_HEARTBEAT_FILENAME_TEMPLATE


class SystemViewProvider(Provider):
    scope = Scope.APP

    @provide
    def heartbeat_reader(self, settings: ApiSettings) -> HeartbeatPort:
        return HeartbeatReader(settings.heartbeat_path)

    @provide
    def freshness_calculator(self, settings: ApiSettings) -> FreshnessPort:
        return FreshnessCalculator(
            sources={
                "funding": settings.funding_path,
                "liquidity": settings.liquidity_path,
                "prices": settings.prices_path,
            }
        )

    @provide
    def bot_config_registry(self, settings: ApiSettings) -> BotConfigPathRegistry:
        return BotConfigPathRegistry({mode: cfg.config_path for mode, cfg in settings.bot_modes.items()})

    @provide
    def bot_gate_state_registry(self, settings: ApiSettings) -> BotGateStatePathRegistry:
        return BotGateStatePathRegistry({mode: cfg.gate_state_path for mode, cfg in settings.bot_modes.items()})

    @provide
    def bot_heartbeat_registry(self, settings: ApiSettings) -> BotHeartbeatPathRegistry:
        # Explicit ``bot_heartbeat_path`` wins; otherwise derive the sibling
        # ``bot_heartbeat_<mode>.json`` next to the gate-state file so older
        # config_api.json entries work without an edit.
        return BotHeartbeatPathRegistry(
            {
                mode: (
                    cfg.bot_heartbeat_path
                    if cfg.bot_heartbeat_path is not None
                    else cfg.gate_state_path.parent / BOT_HEARTBEAT_FILENAME_TEMPLATE.format(mode=mode)
                )
                for mode, cfg in settings.bot_modes.items()
            }
        )

    @provide
    def config_reader(self, registry: BotConfigPathRegistry) -> ConfigSnapshotPort:
        return ConfigSnapshotReader(registry)

    @provide
    def gate_state_reader(self, registry: BotGateStatePathRegistry) -> GateStatePort:
        return GateStateReader(registry)

    @provide
    def entry_scan_reader(self, registry: BotGateStatePathRegistry) -> EntryScanPort:
        return EntryScanReader(registry)

    @provide
    def bot_heartbeat_reader(self, registry: BotHeartbeatPathRegistry) -> BotHeartbeatPort:
        return BotHeartbeatReader(registry)

    @provide
    def daemon_health_interactor(self, reader: HeartbeatPort) -> GetDaemonHealthInteractor:
        return GetDaemonHealthInteractor(reader)

    @provide
    def freshness_interactor(self, calc: FreshnessPort) -> GetFreshnessInteractor:
        return GetFreshnessInteractor(calc)

    @provide
    def config_interactor(self, reader: ConfigSnapshotPort) -> GetConfigSnapshotInteractor:
        return GetConfigSnapshotInteractor(reader)

    @provide
    def gate_state_interactor(self, reader: GateStatePort) -> GetGateStateInteractor:
        return GetGateStateInteractor(reader)

    @provide
    def entry_scan_interactor(self, reader: EntryScanPort) -> GetEntryScanInteractor:
        return GetEntryScanInteractor(reader)

    @provide
    def bot_heartbeat_interactor(self, reader: BotHeartbeatPort) -> GetBotHeartbeatInteractor:
        return GetBotHeartbeatInteractor(reader)
