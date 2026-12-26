"""Reader ports for system_view (hard review #9)."""

from __future__ import annotations

from typing import Protocol

from api.system_view.domain.views import (
    BotHeartbeatView,
    ConfigSnapshotView,
    FreshnessReport,
    GateStateView,
    HeartbeatView,
)
from shared.json_contracts import EntryScanSnapshot


class HeartbeatPort(Protocol):
    def read(self) -> HeartbeatView: ...


class FreshnessPort(Protocol):
    def evaluate(self) -> list[FreshnessReport]: ...


class ConfigSnapshotPort(Protocol):
    def read(self, mode: str) -> ConfigSnapshotView: ...


class GateStatePort(Protocol):
    def read(self, mode: str) -> GateStateView: ...


class EntryScanPort(Protocol):
    def read(self, mode: str) -> EntryScanSnapshot | None:
        """The last scan the engine finished; None before the first one."""
        ...


class BotHeartbeatPort(Protocol):
    def read(self, mode: str) -> BotHeartbeatView: ...
