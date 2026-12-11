"""Port: read the live bot's published surface (shadow-bot lifecycle)."""

from __future__ import annotations

from typing import Protocol

from bot.application.ports.comparison_recorder import LiveSnapshot


class LiveFeedReader(Protocol):
    async def read(self, position_id: str) -> LiveSnapshot | None: ...

    async def open_ids(self) -> list[str]: ...
