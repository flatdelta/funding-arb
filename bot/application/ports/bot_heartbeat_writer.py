"""BotHeartbeatWriter port (per-mode liveness heartbeat)."""

from __future__ import annotations

from typing import Protocol

from shared.json_contracts import BotHeartbeatSnapshot


class BotHeartbeatWriter(Protocol):
    async def write(self, snapshot: BotHeartbeatSnapshot) -> None: ...
