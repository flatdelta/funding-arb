"""JSON heartbeat file writer for Docker HEALTHCHECK."""

from __future__ import annotations

from pathlib import Path

import orjson
import structlog

from data_daemon.domain.models import Heartbeat
from data_daemon.domain.ports import HeartbeatWriter
from shared.json_contracts import heartbeat_to_payload


log = structlog.get_logger()


class JsonHeartbeatWriter(HeartbeatWriter):
    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, heartbeat: Heartbeat) -> None:
        payload = heartbeat_to_payload(heartbeat)
        try:
            self._path.write_bytes(orjson.dumps(payload))
        except Exception as exc:  # pragma: no cover - filesystem write failure
            log.warning("heartbeat_write_failed", error=str(exc))
