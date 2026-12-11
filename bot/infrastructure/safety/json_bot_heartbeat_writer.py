"""JsonBotHeartbeatWriter - per-mode liveness heartbeat file."""

from __future__ import annotations

from pathlib import Path

import orjson
from structlog import get_logger

from bot.application.ports.bot_heartbeat_writer import BotHeartbeatWriter
from shared.json_contracts import BotHeartbeatSnapshot, bot_heartbeat_to_payload


logger = get_logger()


class JsonBotHeartbeatWriter(BotHeartbeatWriter):
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    async def write(self, snapshot: BotHeartbeatSnapshot) -> None:
        payload = bot_heartbeat_to_payload(snapshot)
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_bytes(orjson.dumps(payload))
            tmp.replace(self._path)
        except OSError as exc:  # pragma: no cover - filesystem failure on atomic heartbeat write
            logger.warning("bot_heartbeat_write_failed", error=str(exc), path=str(self._path))
