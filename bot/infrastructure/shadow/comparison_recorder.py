"""SQL recorder for mirror_comparisons - upsert keyed by live id."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text

from bot.application.ports.comparison_recorder import (
    LiveSnapshot,
    MirrorCloseFacts,
    MirrorOpenFacts,
)
from shared.mirror_deltas import (
    delta_fees,
    delta_fill_close_long,
    delta_fill_close_short,
    delta_fill_open_long,
    delta_fill_open_short,
    delta_funding,
)


_log = structlog.get_logger("bot.shadow.comparison")


def _confirm_sec(live: LiveSnapshot) -> Decimal | None:
    if live.created_at is None or live.opened_at is None:
        return None
    return Decimal(str((live.created_at - live.opened_at).total_seconds()))


class SqlComparisonRecorder:
    """ComparisonRecorder over the shadow DB session factory."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def record_open(self, live: LiveSnapshot, mirror: MirrorOpenFacts) -> None:
        qty = live.long_leg_quantity
        measurable = not mirror.late and qty is not None
        d_long = (
            delta_fill_open_long(live=live.long_leg_price, sim=mirror.sim_long_entry, qty=qty)
            if measurable and live.long_leg_price is not None and qty is not None
            else None
        )
        d_short = (
            delta_fill_open_short(live=live.short_leg_price, sim=mirror.sim_short_entry, qty=qty)
            if measurable and live.short_leg_price is not None and qty is not None
            else None
        )
        await self._upsert(
            live,
            kind="mirrored",
            values={
                "late": mirror.late,
                "mirror_opened_at": mirror.opened_at,
                "delta_notify_sec": mirror.delta_notify_sec,
                "delta_confirm_sec": _confirm_sec(live),
                "quantity": None if qty is None else abs(qty),
                "live_long_entry": live.long_leg_price,
                "live_short_entry": live.short_leg_price,
                "sim_long_entry": mirror.sim_long_entry,
                "sim_short_entry": mirror.sim_short_entry,
                "delta_fill_open_long_usd": d_long,
                "delta_fill_open_short_usd": d_short,
                # Copied at OPEN so the funding delta can be window-fair: a
                # late mirror must compare only the funding both sides could
                # see.
                "live_funding_at_open": live.funding_received_usd,
            },
        )
        _log.info("comparison_open_recorded", position_id=live.position_id, late=mirror.late)

    async def record_close(self, live: LiveSnapshot, mirror: MirrorCloseFacts) -> None:
        qty = live.long_leg_quantity
        measurable = not mirror.late and qty is not None
        d_long = (
            delta_fill_close_long(live=live.long_exit_price, sim=mirror.sim_long_exit, qty=qty)
            if measurable and live.long_exit_price is not None and qty is not None
            else None
        )
        d_short = (
            delta_fill_close_short(live=live.short_exit_price, sim=mirror.sim_short_exit, qty=qty)
            if measurable and live.short_exit_price is not None and qty is not None
            else None
        )
        # Window-fair funding: live's NET is cumulative over its hold; the sim
        # accrues only over the mirror's window. Subtracting the open-time copy
        # compares like with like (zero at open for on-time mirrors - degrades
        # to the plain delta exactly).
        at_open = await self._stored_funding_at_open(live.position_id)
        live_window_net = live.funding_received_usd - (at_open if at_open is not None else Decimal(0))
        await self._upsert(
            live,
            kind="mirrored",
            values={
                "late": mirror.late,
                "mirror_closed_at": mirror.closed_at,
                "live_closed_at": live.closed_at,
                "live_close_reason": live.close_reason,
                "live_long_exit": live.long_exit_price,
                "live_short_exit": live.short_exit_price,
                "sim_long_exit": mirror.sim_long_exit,
                "sim_short_exit": mirror.sim_short_exit,
                "delta_fill_close_long_usd": d_long,
                "delta_fill_close_short_usd": d_short,
                "delta_notify_close_sec": mirror.delta_notify_sec,
                "live_funding_usd": live.funding_received_usd,
                "sim_funding_usd": mirror.sim_funding_usd,
                "delta_funding_usd": delta_funding(sim_accrual=mirror.sim_funding_usd, live_net=live_window_net),
                "live_fees_usd": live.fees_paid_usd,
                "sim_fees_usd": mirror.sim_fees_usd,
                "delta_fees_usd": delta_fees(sim=mirror.sim_fees_usd, live=live.fees_paid_usd),
                "live_realized_usd": _live_realized(live),
                "sim_realized_usd": mirror.sim_realized_usd,
            },
        )
        _log.info("comparison_close_recorded", position_id=live.position_id, late=mirror.late)

    async def _stored_funding_at_open(self, position_id: str) -> Decimal | None:
        async with self._session_factory() as session:
            value = (
                await session.execute(
                    text("SELECT live_funding_at_open FROM mirror_comparisons WHERE live_position_id = :id"),
                    {"id": position_id},
                )
            ).scalar_one_or_none()
        return None if value is None else Decimal(str(value))

    async def record_skipped(self, live: LiveSnapshot) -> None:
        await self._upsert(live, kind="counterfactual_skipped", values={})
        _log.info("comparison_skipped_recorded", position_id=live.position_id)

    async def record_unquotable(self, live: LiveSnapshot, venue: str) -> None:
        await self._upsert(live, kind="mirrored", values={"unquotable_venue": venue})
        _log.info("comparison_unquotable_recorded", position_id=live.position_id, venue=venue)

    async def _upsert(self, live: LiveSnapshot, *, kind: str, values: dict[str, Any]) -> None:
        now = datetime.now(UTC)
        base = {
            "live_position_id": live.position_id,
            "kind": kind,
            "symbol": live.symbol,
            "long_exchange": live.long_exchange,
            "short_exchange": live.short_exchange,
            "live_opened_at": live.opened_at,
            "live_created_at": live.created_at,
            "recorded_at": now,
            "updated_at": now,
        }
        payload = base | values
        columns = ", ".join(payload)
        placeholders = ", ".join(f":{k}" for k in payload)
        updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in payload if k not in ("live_position_id", "recorded_at"))
        stmt = text(
            f"INSERT INTO mirror_comparisons ({columns}) VALUES ({placeholders}) "  # noqa: S608 - column names come from this module's literals, not user input
            f"ON CONFLICT (live_position_id) DO UPDATE SET {updates}"
        )
        async with self._session_factory() as session:
            await session.execute(stmt, payload)
            await session.commit()


def _live_realized(live: LiveSnapshot) -> Decimal | None:
    """Live's NET realized via the PositionClosed identity, from copied numbers only: basis(entry/exit
    legs) + funding - fees. None until every input exists - a partial number misleads.
    """
    if (
        live.long_leg_quantity is None
        or live.long_leg_price is None
        or live.short_leg_price is None
        or live.long_exit_price is None
        or live.short_exit_price is None
    ):
        return None
    qty = abs(live.long_leg_quantity)
    basis = (live.long_exit_price - live.long_leg_price) * qty + (live.short_leg_price - live.short_exit_price) * qty
    return basis + live.funding_received_usd - live.fees_paid_usd
