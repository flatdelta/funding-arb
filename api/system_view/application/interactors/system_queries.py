"""Query interactors for system_view - thin orchestration over readers."""

from __future__ import annotations

from api.system_view.application.ports import (
    BotHeartbeatPort,
    ConfigSnapshotPort,
    EntryScanPort,
    FreshnessPort,
    GateStatePort,
    HeartbeatPort,
)
from api.system_view.domain.views import (
    BotHeartbeatView,
    ConfigSnapshotView,
    FreshnessReport,
    GateStateView,
    HeartbeatView,
)
from shared.json_contracts import EntryScanSnapshot


class GetDaemonHealthInteractor:
    def __init__(self, reader: HeartbeatPort) -> None:
        self._reader = reader

    def execute(self) -> HeartbeatView:
        return self._reader.read()


class GetFreshnessInteractor:
    def __init__(self, calculator: FreshnessPort) -> None:
        self._calc = calculator

    def execute(self) -> list[FreshnessReport]:
        return self._calc.evaluate()


class GetConfigSnapshotInteractor:
    def __init__(self, reader: ConfigSnapshotPort) -> None:
        self._reader = reader

    def execute(self, mode: str) -> ConfigSnapshotView:
        return self._reader.read(mode)


class GetGateStateInteractor:
    def __init__(self, reader: GateStatePort) -> None:
        self._reader = reader

    def execute(self, mode: str) -> GateStateView:
        return self._reader.read(mode)


class GetEntryScanInteractor:
    def __init__(self, reader: EntryScanPort) -> None:
        self._reader = reader

    def execute(self, mode: str) -> EntryScanSnapshot | None:
        return self._reader.read(mode)


class GetBotHeartbeatInteractor:
    def __init__(self, reader: BotHeartbeatPort) -> None:
        self._reader = reader

    def execute(self, mode: str) -> BotHeartbeatView:
        return self._reader.read(mode)
