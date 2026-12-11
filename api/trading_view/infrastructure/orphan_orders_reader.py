"""Read-only projection of orphaned filled orders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.trading_view.domain.views import OrphanOrderRow
from api.trading_view.infrastructure.trades_reader import _coerce_datetime


# COALESCE(filled_at, updated_at) - the fill moment anchors the report period;
# updated_at is the defensive fallback for legacy rows where the writer
# recorded the fill without stamping filled_at.
_ORPHANS_SELECT = """
SELECT
    o.id AS order_id,
    o.position_id,
    o.leg_role,
    o.exchange,
    o.symbol,
    o.fill_price,
    o.filled_quantity,
    o.fees_paid_usd,
    o.fees_source,
    COALESCE(o.filled_at, o.updated_at) AS happened_at
FROM v_api_orders o
LEFT JOIN v_api_positions p ON p.id = o.position_id
WHERE o.state = 'filled'
  AND p.id IS NULL
  AND COALESCE(o.filled_at, o.updated_at) >= :since
  AND COALESCE(o.filled_at, o.updated_at) < :until
  AND o.updated_at < :settled_before
ORDER BY COALESCE(o.filled_at, o.updated_at) ASC, o.id ASC
"""


class OrphanOrdersReader:
    def __init__(self, registry: BotEngineRegistry) -> None:
        self._registry = registry

    async def list_orphans(
        self,
        mode: str,
        *,
        since: datetime,
        until: datetime,
        settled_before: datetime,
    ) -> list[OrphanOrderRow]:
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            result = await session.execute(
                text(_ORPHANS_SELECT),
                {"since": since, "until": until, "settled_before": settled_before},
            )
            return [_row_to_view(dict(row)) for row in result.mappings()]


def _row_to_view(r: dict[str, Any]) -> OrphanOrderRow:
    return OrphanOrderRow(
        order_id=r["order_id"],
        position_id=r["position_id"],
        leg_role=r["leg_role"],
        exchange=r["exchange"],
        symbol=r["symbol"],
        fill_price=None if r["fill_price"] is None else float(r["fill_price"]),
        filled_quantity=None if r["filled_quantity"] is None else float(r["filled_quantity"]),
        fees_paid_usd=float(r["fees_paid_usd"]),
        fees_source=None if r["fees_source"] is None else str(r["fees_source"]),
        happened_at=_coerce_datetime(r["happened_at"]),
    )
