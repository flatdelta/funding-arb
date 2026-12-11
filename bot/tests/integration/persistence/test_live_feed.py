from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.infrastructure.shadow.live_feed import PsycopgLiveFeed
from bot.tests.integration.persistence.test_shadow_positions_feed import (
    _insert_position,
    _set_state,
)


async def test_read_missing_row_is_none(postgres_url: str) -> None:
    feed = PsycopgLiveFeed(postgres_url)
    assert await feed.read("never-existed") is None


async def test_open_ids_lists_only_open_rows(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _insert_position(session_factory, position_id="feed-open", state="open", symbol="BTCUSDT")
    await _insert_position(session_factory, position_id="feed-closed", state="open", symbol="ETHUSDT")
    await _set_state(session_factory, "feed-closed", "closed")

    feed = PsycopgLiveFeed(postgres_url)
    ids = await feed.open_ids()
    assert "feed-open" in ids and "feed-closed" not in ids

    snap = await feed.read("feed-open")
    assert snap is not None and snap.symbol == "BTCUSDT"


async def test_malformed_doorbell_is_dropped_and_the_stream_lives(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    feed = PsycopgLiveFeed(postgres_url)
    await feed.connect()
    try:
        async with session_factory() as s:
            await s.execute(text("SELECT pg_notify('shadow_positions', 'not json at all')"))
            await s.commit()
        await _insert_position(session_factory, position_id="feed-valid", state="open", symbol="SOLUSDT")

        gen = feed.events()
        event = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
        await gen.aclose()
        # The garbage was logged and dropped; the first YIELDED event is the
        # real one.
        assert event.position_id == "feed-valid" and event.event == "opened"
    finally:
        await feed.close()


async def test_close_swallows_a_broken_connection() -> None:
    feed = PsycopgLiveFeed("postgresql://ignored")

    class _BrokenConn:
        async def close(self) -> None:
            raise RuntimeError("socket already dead")

    feed._listen_conn = _BrokenConn()  # type: ignore[assignment]
    await feed.close()  # must not raise
    assert feed._listen_conn is None


async def test_events_ends_when_the_notify_stream_ends() -> None:
    feed = PsycopgLiveFeed("postgresql://ignored")

    class _EndingConn:
        def notifies(self) -> Any:
            async def _gen():
                return
                yield  # pragma: no cover - makes this an async generator

            return _gen()

    feed._listen_conn = _EndingConn()  # type: ignore[assignment]
    events = [e async for e in feed.events()]
    assert events == []
