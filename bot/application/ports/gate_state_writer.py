"""The contract the bot uses to publish its kill / halt / pre-liquidation state for out-of-process
consumers - primarily the funding-dashboard API's ``/api/v1/bots/{mode}/gates`` endpoint. The
corresponding API reader is ``api/system_view/infrastructure/gate_state_reader.py``.
"""

from __future__ import annotations

from typing import Protocol

from bot.application.dto.gate_state import GateStateSnapshot


class GateStateWriter(Protocol):
    async def write(self, snapshot: GateStateSnapshot) -> None: ...
    async def read_previous(self) -> GateStateSnapshot | None:
        """Best-effort read of the last written snapshot, or None."""
        ...
