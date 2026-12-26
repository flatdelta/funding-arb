"""Reads the engine's last scan for entries, written next to its gate state."""

from __future__ import annotations

import orjson

from api.system_view.infrastructure.path_registry import BotGateStatePathRegistry
from shared.json_contracts import EntryScanSnapshot, entry_scan_from_payload, entry_scan_path


class EntryScanReader:
    def __init__(self, registry: BotGateStatePathRegistry) -> None:
        self._registry = registry

    def read(self, mode: str) -> EntryScanSnapshot | None:
        path = entry_scan_path(self._registry.path_for(mode))
        try:
            return entry_scan_from_payload(orjson.loads(path.read_bytes()))
        except ValueError, OSError:
            return None
