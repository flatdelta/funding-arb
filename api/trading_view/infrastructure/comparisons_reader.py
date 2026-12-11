"""Shadow comparison rows over the published ``v_api_mirror_comparisons``."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.trading_view.domain.views import MirrorComparisonRow


_CLOSED_SELECT = """
SELECT live_position_id, kind, symbol, long_exchange, short_exchange,
       late, quality, unquotable_venue, live_close_reason,
       live_opened_at, live_closed_at, mirror_opened_at, mirror_closed_at,
       delta_confirm_sec, delta_notify_sec, delta_notify_close_sec,
       delta_fill_open_long_usd, delta_fill_open_short_usd,
       delta_fill_close_long_usd, delta_fill_close_short_usd,
       delta_funding_usd, delta_fees_usd,
       live_realized_usd, sim_realized_usd
FROM v_api_mirror_comparisons
WHERE kind = 'mirrored' AND live_closed_at >= :since AND live_closed_at < :until
ORDER BY live_closed_at DESC
LIMIT :limit
"""

_STATE_COUNTS = """
SELECT
    count(*) FILTER (WHERE kind = 'mirrored' AND live_closed_at IS NULL)      AS open_mirrors,
    count(*) FILTER (WHERE kind = 'counterfactual_skipped')                   AS skipped,
    count(*) FILTER (WHERE unquotable_venue IS NOT NULL)                      AS unquotable
FROM v_api_mirror_comparisons
"""


class ComparisonsReader:
    def __init__(self, registry: BotEngineRegistry) -> None:
        self._registry = registry

    async def list_closed(
        self,
        mode: str,
        *,
        since: datetime,
        until: datetime,
        limit: int = 200,
    ) -> list[MirrorComparisonRow]:
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            result = await session.execute(text(_CLOSED_SELECT), {"since": since, "until": until, "limit": limit})
            return [_row(dict(r)) for r in result.mappings()]

    async def state_counts(self, mode: str) -> tuple[int, int, int]:
        """(open_mirrors, counterfactual_skipped, unquotable) - whole table."""
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            row = (await session.execute(text(_STATE_COUNTS))).mappings().one()
            return int(row["open_mirrors"]), int(row["skipped"]), int(row["unquotable"])


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _row(r: dict[str, Any]) -> MirrorComparisonRow:
    return MirrorComparisonRow(
        live_position_id=r["live_position_id"],
        symbol=r["symbol"],
        long_exchange=r["long_exchange"],
        short_exchange=r["short_exchange"],
        late=bool(r["late"]),
        quality=r["quality"],
        unquotable_venue=r["unquotable_venue"],
        live_close_reason=r["live_close_reason"],
        live_opened_at=r["live_opened_at"],
        live_closed_at=r["live_closed_at"],
        delta_confirm_sec=_dec(r["delta_confirm_sec"]),
        delta_notify_sec=_dec(r["delta_notify_sec"]),
        delta_notify_close_sec=_dec(r["delta_notify_close_sec"]),
        delta_fill_open_long_usd=_dec(r["delta_fill_open_long_usd"]),
        delta_fill_open_short_usd=_dec(r["delta_fill_open_short_usd"]),
        delta_fill_close_long_usd=_dec(r["delta_fill_close_long_usd"]),
        delta_fill_close_short_usd=_dec(r["delta_fill_close_short_usd"]),
        delta_funding_usd=_dec(r["delta_funding_usd"]),
        delta_fees_usd=_dec(r["delta_fees_usd"]),
        live_realized_usd=_dec(r["live_realized_usd"]),
        sim_realized_usd=_dec(r["sim_realized_usd"]),
    )
