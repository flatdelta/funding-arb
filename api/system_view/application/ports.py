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


class HeartbeatPort(Protocol):
    def read(self) -> HeartbeatView: ...


class FreshnessPort(Protocol):
    def evaluate(self) -> list[FreshnessReport]: ...


class ConfigSnapshotPort(Protocol):
    def read(self, mode: str) -> ConfigSnapshotView: ...


class GateStatePort(Protocol):
    def read(self, mode: str) -> GateStateView: ...


class BotHeartbeatPort(Protocol):
    def read(self, mode: str) -> BotHeartbeatView: ...
