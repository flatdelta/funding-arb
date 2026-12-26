"""The engine's journal of refused entries, over ``v_api_entry_rejections``."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.trading_view.domain.views import EntryRejectionGroup


_HAS_VIEW = "SELECT to_regclass('v_api_entry_rejections') IS NOT NULL"

# For a shortage of margin the engine writes the venue into ``detail``; for the
# other reasons it is free text.
_GROUPS = """
SELECT symbol, long_exchange, short_exchange, rejection AS reason,
       array_agg(DISTINCT detail) FILTER (WHERE rejection = 'unsafe_margin' AND detail IS NOT NULL) AS venues,
       count(*) AS times, min(created_at) AS first_at, max(created_at) AS last_at
FROM v_api_entry_rejections
WHERE created_at >= :since
GROUP BY symbol, long_exchange, short_exchange, rejection
ORDER BY last_at DESC, symbol, long_exchange, short_exchange, rejection
"""


class EntryRejectionsReader:
    def __init__(self, registry: BotEngineRegistry) -> None:
        self._registry = registry

    async def list_groups(self, mode: str, *, since: datetime) -> list[EntryRejectionGroup] | None:
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            if not (await session.execute(text(_HAS_VIEW))).scalar_one():
                return None
            result = await session.execute(text(_GROUPS), {"since": since})
            return [EntryRejectionGroup(**{**row, "venues": tuple(row["venues"] or ())}) for row in result.mappings()]
