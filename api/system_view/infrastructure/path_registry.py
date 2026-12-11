"""Per-bot file-path registries for system_view."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from api.api_platform.application.errors import ModeNotConfiguredError


class _PathRegistry:
    def __init__(self, paths: Mapping[str, Path], *, kind: str) -> None:
        self._paths: dict[str, Path] = dict(paths)
        self._kind = kind

    def known_modes(self) -> set[str]:
        return set(self._paths)

    def path_for(self, mode: str) -> Path:
        if mode not in self._paths:  # pragma: no cover - guard for unknown mode (covered by FastAPI 404 path)
            raise ModeNotConfiguredError(f"bot mode {mode!r} has no {self._kind} path configured")
        return self._paths[mode]


class BotConfigPathRegistry(_PathRegistry):
    def __init__(self, paths: Mapping[str, Path]) -> None:
        super().__init__(paths, kind="config")


class BotGateStatePathRegistry(_PathRegistry):
    def __init__(self, paths: Mapping[str, Path]) -> None:
        super().__init__(paths, kind="gate-state")


class BotHeartbeatPathRegistry(_PathRegistry):
    def __init__(self, paths: Mapping[str, Path]) -> None:
        super().__init__(paths, kind="bot-heartbeat")
