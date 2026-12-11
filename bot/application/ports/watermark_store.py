"""Persists the ExitPolicy inversion watermark per-position. Kept separate from PositionRepository so
Position stays a pure business aggregate.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from bot.domain.entities.position_types import PositionId


class InversionWatermarkStore(Protocol):
    async def get(self, position_id: PositionId) -> datetime | None: ...
    async def set(self, position_id: PositionId, at: datetime | None) -> None: ...
