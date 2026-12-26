"""The refusal journal: one item per pair and reason, over the bot's published view."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.tests.trading_view.conftest import TEST_MODE
from api.trading_view.application.interactors.rejections_queries import GetEntryRejectionsInteractor
from api.trading_view.infrastructure.entry_rejections_reader import EntryRejectionsReader


_NOW = datetime.now(UTC)
_URL = f"/api/v1/bots/{TEST_MODE}/entry-rejections"


async def _refuse(
    sf: async_sessionmaker[AsyncSession],
    reason: str,
    *,
    hours_ago: float,
    symbol: str = "BTCUSDT",
    detail: str | None = None,
) -> None:
    async with sf() as session:
        await session.execute(
            text(
                "INSERT INTO entry_rejections (id, created_at, symbol, long_exchange, short_exchange, rejection, detail) "
                "VALUES (gen_random_uuid(), :at, :symbol, 'gate', 'aster', :reason, :detail)"
            ),
            {"at": _NOW - timedelta(hours=hours_ago), "symbol": symbol, "reason": reason, "detail": detail},
        )
        await session.commit()


async def test_repeats_are_one_item_and_the_latest_comes_first(
    session_factory: async_sessionmaker[AsyncSession],
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    for hours in (30, 20, 10):
        await _refuse(session_factory, "max_positions_reached", hours_ago=hours, detail="max_positions reached (6)")
    await _refuse(session_factory, "unsafe_margin", hours_ago=5, detail="gate")
    await _refuse(session_factory, "unsafe_margin", hours_ago=4, detail="aster")
    await _refuse(session_factory, "unsafe_margin", hours_ago=2, detail="aster")
    await _refuse(session_factory, "spread_too_shallow", hours_ago=1, symbol="ETHUSDT")

    body = trading_client.get(_URL, headers=auth_headers).json()

    assert (body["available"], body["records"], body["total"]) == (True, 7, 3)
    assert [(i["symbol"], i["reason"], i["times"], i["venues"]) for i in body["items"]] == [
        ("ETHUSDT", "spread_too_shallow", 1, []),
        ("BTCUSDT", "unsafe_margin", 3, ["aster", "gate"]),
        ("BTCUSDT", "max_positions_reached", 3, []),
    ]
    last = body["items"][-1]
    assert datetime.fromisoformat(last["last_at"]) - datetime.fromisoformat(last["first_at"]) == timedelta(hours=20)


async def test_older_refusals_need_a_longer_window(
    session_factory: async_sessionmaker[AsyncSession],
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    await _refuse(session_factory, "score_too_low", hours_ago=8 * 24)

    week = trading_client.get(_URL, headers=auth_headers).json()
    assert (week["available"], week["total"], week["items"]) == (True, 0, [])
    assert trading_client.get(_URL, params={"days": 9}, headers=auth_headers).json()["total"] == 1


@pytest.mark.parametrize("days", [0, 31])
def test_the_window_is_one_to_thirty_days(trading_client: TestClient, auth_headers: dict[str, str], days: int) -> None:
    assert trading_client.get(_URL, params={"days": days}, headers=auth_headers).status_code == 422


async def test_a_database_without_the_view_is_not_an_empty_journal(db_url: str) -> None:
    # pg_catalog alone: the state of an engine that has not run migration 0023.
    registry = BotEngineRegistry({TEST_MODE: f"{db_url}?options=-csearch_path%3Dpg_catalog"})

    answer = await GetEntryRejectionsInteractor(EntryRejectionsReader(registry)).execute(TEST_MODE, days=7)

    assert (answer.available, answer.groups) == (False, [])
