"""Writes the last scan for entries as JSON, atomically (tmp file + rename)."""

from __future__ import annotations

from pathlib import Path

import orjson
from structlog import get_logger

from bot.application.ports.entry_scan_writer import EntryScanWriter
from shared.json_contracts import EntryScanSnapshot, entry_scan_to_payload


logger = get_logger()


class JsonEntryScanWriter(EntryScanWriter):
    def __init__(self, path: Path) -> None:
        self._path = path

    def write(self, snapshot: EntryScanSnapshot) -> None:
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(orjson.dumps(entry_scan_to_payload(snapshot)))
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("entry_scan_write_failed", error=str(exc), path=str(self._path))
