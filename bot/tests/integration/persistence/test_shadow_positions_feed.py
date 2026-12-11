"""live-trades-feed (shadow-bot module 1): trigger, payload, view contract."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


_CHANNEL = "shadow_positions"

# How long to wait for a doorbell that should ring.
_RING_TIMEOUT_SEC = 2.0

# How long to listen when asserting SILENCE.
_SILENCE_WINDOW_SEC = 0.3


class _Listener:
    """LISTEN on the channel; collect payloads as they arrive."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn.replace("postgresql+psycopg://", "postgresql://")
        self._conn: psycopg.AsyncConnection[Any] | None = None

    async def __aenter__(self) -> _Listener:
        self._conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
        await self._conn.execute(f"LISTEN {_CHANNEL}")
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._conn is not None
        await self._conn.close()

    async def next_payload(self, within: float = _RING_TIMEOUT_SEC) -> dict[str, Any]:
        assert self._conn is not None
        gen = self._conn.notifies()
        note = await asyncio.wait_for(gen.__anext__(), timeout=within)
        await gen.aclose()
        payload: dict[str, Any] = json.loads(note.payload)
        return payload

    async def assert_silent(self, window: float = _SILENCE_WINDOW_SEC) -> None:
        assert self._conn is not None
        gen = self._conn.notifies()
        try:
            note = await asyncio.wait_for(gen.__anext__(), timeout=window)
        except TimeoutError:
            return
        finally:
            await gen.aclose()
        raise AssertionError(f"expected silence, got: {note.payload}")


async def _insert_position(
    sf: async_sessionmaker[AsyncSession],
    *,
    position_id: str,
    state: str,
    symbol: str = "BTCUSDT",
) -> None:
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO positions (
                    id, symbol, long_exchange, short_exchange, dex_side_kind, state,
                    opened_at, closed_at,
                    long_leg_exchange, long_leg_quantity, long_leg_price,
                    short_leg_exchange, short_leg_quantity, short_leg_price,
                    funding_received_usd, fees_paid_usd,
                    created_at, updated_at
                ) VALUES (
                    :id, :symbol, 'aster', 'binance', 'long', :state,
                    :opened_at, NULL,
                    'aster', '1.0', '100.0',
                    'binance', '-1.0', '100.0',
                    '0', '0',
                    :now, :now
                )
                """
            ),
            {
                "id": position_id,
                "symbol": symbol,
                "state": state,
                "opened_at": datetime.now(UTC) - timedelta(seconds=3),
                "now": datetime.now(UTC),
            },
        )
        await session.commit()


async def _set_state(
    sf: async_sessionmaker[AsyncSession],
    position_id: str,
    state: str,
) -> None:
    async with sf() as session:
        await session.execute(
            text("UPDATE positions SET state = :state, updated_at = :now WHERE id = :id"),
            {"state": state, "id": position_id, "now": datetime.now(UTC)},
        )
        await session.commit()


# Unit-ish: which transitions ring


async def test_open_transition_fires_opened(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-open", state="open")
        payload = await listener.next_payload()
        assert payload["event"] == "opened"
        assert payload["position_id"] == "sp-open"

        # UPDATE from a non-open state into open rings too.
        await _insert_position(session_factory, position_id="sp-pending", state="pending", symbol="ETHUSDT")
        await listener.assert_silent()  # pending is not a fact for the mirror
        await _set_state(session_factory, "sp-pending", "open")
        payload = await listener.next_payload()
        assert (payload["event"], payload["position_id"]) == ("opened", "sp-pending")


async def test_close_transition_fires_closed_and_idempotent_save_is_silent(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-close", state="open")
        await listener.next_payload()  # drain the opened ring

        await _set_state(session_factory, "sp-close", "closed")
        payload = await listener.next_payload()
        assert (payload["event"], payload["position_id"]) == ("closed", "sp-close")

        # closed -> closed (idempotent save lists state in SET, unchanged).
        await _set_state(session_factory, "sp-close", "closed")
        await listener.assert_silent()


async def test_failed_insert_fires_failed(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-fail", state="failed")
        payload = await listener.next_payload()
        assert (payload["event"], payload["position_id"]) == ("failed", "sp-fail")


async def test_non_state_update_is_silent(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Fee reconcile rewrites money columns without touching state - UPDATE OF state keeps the trigger
    out of that path entirely.
    """
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-money", state="open")
        await listener.next_payload()

        async with session_factory() as session:
            await session.execute(
                text("UPDATE positions SET fees_paid_usd = '1.23' WHERE id = 'sp-money'"),
            )
            await session.commit()
        await listener.assert_silent()


# Integration contract


async def test_payload_shape(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Keys-only payload: id + event + commit time, nothing else - the row is re-read through the view,
    the payload never grows.
    """
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-shape", state="open")
        payload = await listener.next_payload()

    assert set(payload.keys()) == {"position_id", "event", "at"}
    at = datetime.fromisoformat(payload["at"])
    assert at.tzinfo is not None
    assert abs((datetime.now(UTC) - at).total_seconds()) < 5.0


async def test_view_carries_the_contract_columns(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _insert_position(session_factory, position_id="sp-view", state="open")
    async with session_factory() as session:
        row = (
            (await session.execute(text("SELECT * FROM v_shadow_live_positions WHERE id = 'sp-view'")))
            .mappings()
            .first()
        )
    assert row is not None
    expected = {
        "id", "symbol", "long_exchange", "short_exchange", "dex_side_kind", "state",
        "opened_at", "closed_at", "created_at", "updated_at",
        "long_leg_quantity", "long_leg_price", "short_leg_quantity", "short_leg_price",
        "long_exit_price", "short_exit_price", "close_reason", "close_branch",
        "funding_received_usd", "fees_paid_usd",
    }  # fmt: skip
    assert expected <= set(row.keys())
    # The delta_confirm pair is present and ordered sanely.
    assert row["created_at"] >= row["opened_at"]


async def test_manual_sql_close_fires_like_a_bot_close(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The siren runbook closes positions with raw SQL; a row trigger cannot tell the operator from the
    bot - a property, not a hole.
    """
    async with _Listener(postgres_url) as listener:
        await _insert_position(session_factory, position_id="sp-manual", state="open")
        await listener.next_payload()

        async with session_factory() as session:
            await session.execute(
                text("UPDATE positions SET state = 'closed', close_reason = 'manual' WHERE id = 'sp-manual'"),
            )
            await session.commit()
        payload = await listener.next_payload()
        assert (payload["event"], payload["position_id"]) == ("closed", "sp-manual")


# Boundary


async def test_notify_without_listener_costs_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """With zero LISTEN connections the writes must sail through - the live bot must never feel the
    observer's absence.
    """
    await _insert_position(session_factory, position_id="sp-alone", state="open")
    await _set_state(session_factory, "sp-alone", "closed")
    async with session_factory() as session:
        state = (await session.execute(text("SELECT state FROM positions WHERE id = 'sp-alone'"))).scalar_one()
    assert state == "closed"


async def test_trigger_survives_bot_schema_migration(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """alembic upgrade head (the repo-root fixture already ran it) creates the full set: function,
    trigger, view.
    """
    async with session_factory() as session:
        trigger = (
            await session.execute(
                text("SELECT tgname FROM pg_trigger WHERE tgname = 'trg_shadow_positions'"),
            )
        ).scalar_one_or_none()
        view = (await session.execute(text("SELECT to_regclass('v_shadow_live_positions')"))).scalar_one()
    assert trigger == "trg_shadow_positions"
    assert view is not None


# Behaviour: the latency class


async def test_commit_to_notification_latency_is_milliseconds(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Fixes the latency CLASS (push, not poll) - not a benchmark."""
    async with _Listener(postgres_url) as listener:
        started = time.monotonic()
        await _insert_position(session_factory, position_id="sp-fast", state="open")
        await listener.next_payload()
        elapsed = time.monotonic() - started
    assert elapsed < 0.5, f"commit->notify took {elapsed:.3f}s - polling-class, not push"
