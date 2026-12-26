"""What the engine refused to open lately."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from api.trading_view.application.ports import EntryRejectionsPort
from api.trading_view.domain.views import EntryRejections


class GetEntryRejectionsInteractor:
    def __init__(self, reader: EntryRejectionsPort) -> None:
        self._reader = reader

    async def execute(self, mode: str, *, days: int, now: datetime | None = None) -> EntryRejections:
        since = (now if now is not None else datetime.now(UTC)) - timedelta(days=days)
        groups = await self._reader.list_groups(mode, since=since)
        return EntryRejections(available=groups is not None, since=since, groups=groups or [])
