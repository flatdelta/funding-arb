"""psycopg LISTEN + view reader over funding_bot_live (mirror side)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import structlog
from psycopg.rows import dict_row

from bot.application.ports.comparison_recorder import LiveSnapshot


_log = structlog.get_logger("bot.shadow.live_feed")

_CHANNEL = "shadow_positions"

_SNAPSHOT_SQL = "SELECT * FROM v_shadow_live_positions WHERE id = %(id)s"
_OPEN_IDS_SQL = "SELECT id FROM v_shadow_live_positions WHERE state = 'open'"


@dataclass(frozen=True, slots=True)
class FeedEvent:
    position_id: str
    event: str
    at: datetime | None
    received_at: datetime


class PsycopgLiveFeed:
    """LiveFeedReader + the event stream, over the live DSN."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn.replace("postgresql+psycopg://", "postgresql://")
        self._listen_conn: psycopg.AsyncConnection[Any] | None = None

    # event stream

    async def connect(self) -> None:
        await self.close()
        self._listen_conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
        await self._listen_conn.execute(f"LISTEN {_CHANNEL}")
        _log.info("live_feed_listening", channel=_CHANNEL)

    async def close(self) -> None:
        if self._listen_conn is not None:
            try:
                await self._listen_conn.close()
            except Exception:
                _log.warning("live_feed_close_failed")
            self._listen_conn = None

    async def events(self) -> AsyncIterator[FeedEvent]:
        """Yield doorbells as they arrive. Raises on a broken stream - the caller reconnects and
        reconciles.
        """
        assert self._listen_conn is not None, "connect() first"
        async for note in self._listen_conn.notifies():
            received = datetime.now(UTC)
            try:
                payload = json.loads(note.payload)
                position_id = str(payload["position_id"])
                event = str(payload["event"])
                raw_at = payload.get("at")
                at = datetime.fromisoformat(raw_at) if isinstance(raw_at, str) else None
            except ValueError, KeyError, TypeError:
                # A malformed doorbell is logged and dropped - the next
                # reconcile sweep covers whatever it was announcing.
                _log.warning("live_feed_malformed_payload", payload=note.payload[:200])
                continue
            yield FeedEvent(position_id=position_id, event=event, at=at, received_at=received)

    # LiveFeedReader

    async def read(self, position_id: str) -> LiveSnapshot | None:
        async with await psycopg.AsyncConnection.connect(self._dsn, autocommit=True, row_factory=dict_row) as conn:
            cur = await conn.execute(_SNAPSHOT_SQL, {"id": position_id})
            row = await cur.fetchone()
        if row is None:
            return None
        return _to_snapshot(row)

    async def open_ids(self) -> list[str]:
        async with await psycopg.AsyncConnection.connect(self._dsn, autocommit=True, row_factory=dict_row) as conn:
            cur = await conn.execute(_OPEN_IDS_SQL)
            rows = await cur.fetchall()
        return [str(r["id"]) for r in rows]


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _to_snapshot(r: dict[str, Any]) -> LiveSnapshot:
    return LiveSnapshot(
        position_id=str(r["id"]),
        symbol=str(r["symbol"]),
        long_exchange=str(r["long_exchange"]),
        short_exchange=str(r["short_exchange"]),
        state=str(r["state"]),
        opened_at=r["opened_at"],
        created_at=r["created_at"],
        closed_at=r["closed_at"],
        long_leg_quantity=_dec(r["long_leg_quantity"]),
        long_leg_price=_dec(r["long_leg_price"]),
        short_leg_quantity=_dec(r["short_leg_quantity"]),
        short_leg_price=_dec(r["short_leg_price"]),
        long_exit_price=_dec(r["long_exit_price"]),
        short_exit_price=_dec(r["short_exit_price"]),
        close_reason=None if r["close_reason"] is None else str(r["close_reason"]),
        funding_received_usd=_dec(r["funding_received_usd"]) or Decimal(0),
        fees_paid_usd=_dec(r["fees_paid_usd"]) or Decimal(0),
    )
