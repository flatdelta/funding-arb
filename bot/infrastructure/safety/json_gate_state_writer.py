"""Writes the :class:`GateStateSnapshot` atomically as JSON. Atomic = ``tempfile + os.replace`` - on
POSIX that's a single rename(2), so a concurrent reader (the funding-API) sees either the previous
file or the next one, never partial JSON.
"""

from __future__ import annotations

from pathlib import Path

import orjson
from structlog import get_logger

from bot.application.dto.gate_state import GateStateSnapshot
from bot.application.ports.gate_state_writer import GateStateWriter
from shared.json_contracts import gate_state_from_payload, gate_state_to_payload


logger = get_logger()


class JsonGateStateWriter(GateStateWriter):
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    async def read_previous(self) -> GateStateSnapshot | None:
        """Parse our own last file - used once at startup to carry ``since`` across restarts. Any
        read/parse failure is just "no previous".
        """
        try:
            raw = orjson.loads(self._path.read_bytes())
        except OSError, orjson.JSONDecodeError:
            return None
        return gate_state_from_payload(raw)

    async def write(self, snapshot: GateStateSnapshot) -> None:
        payload = gate_state_to_payload(snapshot)
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_bytes(orjson.dumps(payload))
            tmp.replace(self._path)
        except OSError as exc:  # pragma: no cover - filesystem failure on atomic gate-state write
            logger.warning("gate_state_write_failed", error=str(exc), path=str(self._path))
