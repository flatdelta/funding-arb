"""The shadow system end-to-end: live commit -> doorbell -> mirror -> record."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import psycopg
import pytest_asyncio
from sqlalchemy import text

from bot.application.use_cases.mirror_lifecycle import MirrorEvent, MirrorLifecycle
from bot.infrastructure.persistence.database import build_engine, build_session_factory
from bot.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from bot.infrastructure.shadow.comparison_recorder import SqlComparisonRecorder
from bot.infrastructure.shadow.live_feed import PsycopgLiveFeed
from bot.infrastructure.shadow.sim_execution import SimMirrorExecution
from bot.tests.integration.persistence.test_shadow_positions_feed import (
    _insert_position,
    _set_state,
)
from bot.tests.unit.application._fakes.ports import FakeClock, FakeEventBus
from bot.tests.unit.infrastructure.shadow.test_sim_execution import _FakeExecutor


_SHADOW_DB = "funding_bot_shadow_test"


def _migrate_to_head(database_url: str) -> None:
    import os

    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", database_url)
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        command.upgrade(cfg, "head")
    finally:
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


@pytest_asyncio.fixture(scope="session")
async def shadow_url(postgres_url: str) -> str:
    """A second database in the same container - production's split."""
    admin_dsn = postgres_url.replace("postgresql+psycopg://", "postgresql://")
    async with await psycopg.AsyncConnection.connect(admin_dsn, autocommit=True) as conn:
        exists = await (await conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (_SHADOW_DB,))).fetchone()
        if not exists:
            await conn.execute(f'CREATE DATABASE "{_SHADOW_DB}"')
    url = postgres_url.rsplit("/", 1)[0] + f"/{_SHADOW_DB}"
    await asyncio.to_thread(_migrate_to_head, url)
    return url


@pytest_asyncio.fixture
async def shadow_stack(shadow_url: str):
    engine = build_engine(shadow_url)
    sf = build_session_factory(engine)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM mirror_comparisons"))
        await conn.execute(text("DELETE FROM trades"))
        await conn.execute(text("DELETE FROM positions"))

    def uow_factory() -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(session_factory=sf, event_bus=FakeEventBus())

    yield sf, uow_factory
    await engine.dispose()


async def _next_event(feed: PsycopgLiveFeed) -> MirrorEvent:
    gen = feed.events()
    fe = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
    await gen.aclose()
    return MirrorEvent(position_id=fe.position_id, event=fe.event, at=fe.at, received_at=fe.received_at)


async def test_full_live_cycle_produces_one_mirror_and_one_comparison(
    postgres_url,
    session_factory,
    shadow_stack,
) -> None:
    shadow_sf, shadow_uow = shadow_stack
    executor = _FakeExecutor(prices={"aster": Decimal("1.01"), "binance": Decimal("1.00")})
    feed = PsycopgLiveFeed(postgres_url)
    lifecycle = MirrorLifecycle(
        feed=feed,
        execution=SimMirrorExecution(
            executor=executor,
            uow_factory=shadow_uow,
            clock=FakeClock(current=datetime.now(UTC)),
        ),
        recorder=SqlComparisonRecorder(shadow_sf),
    )
    await feed.connect()
    try:
        # live opens -> doorbell -> mirror opens in the SHADOW db
        await _insert_position(session_factory, position_id="e2e-1", state="open", symbol="ACEUSDT")
        await lifecycle.handle_event(await _next_event(feed))

        async with shadow_sf() as s:
            state = (await s.execute(text("SELECT state FROM positions WHERE id='e2e-1'"))).scalar_one()
        assert state == "open"

        # live closes (BY THE BOT's shape of UPDATE) -> mirror closes, row
        # completes
        await _set_state(session_factory, "e2e-1", "closed")
        await lifecycle.handle_event(await _next_event(feed))

        async with shadow_sf() as s:
            mirror_state = (await s.execute(text("SELECT state FROM positions WHERE id='e2e-1'"))).scalar_one()
            trade_n = (await s.execute(text("SELECT count(*) FROM trades WHERE position_id='e2e-1'"))).scalar_one()
            row = (
                (await s.execute(text("SELECT * FROM mirror_comparisons WHERE live_position_id='e2e-1'")))
                .mappings()
                .one()
            )
        assert mirror_state == "closed" and trade_n == 1
        assert row["late"] is False
        assert row["delta_notify_sec"] is not None and row["delta_confirm_sec"] is not None
        assert row["sim_long_entry"] == Decimal("1.01")
        assert row["delta_funding_usd"] is not None and row["sim_realized_usd"] is not None
    finally:
        await feed.close()


async def test_manual_sql_close_is_mirrored(
    postgres_url,
    session_factory,
    shadow_stack,
) -> None:
    """The siren runbook's raw UPDATE is indistinguishable from a bot close - pinned end-to-end through
    the real trigger.
    """
    shadow_sf, shadow_uow = shadow_stack
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    feed = PsycopgLiveFeed(postgres_url)
    lifecycle = MirrorLifecycle(
        feed=feed,
        execution=SimMirrorExecution(
            executor=executor,
            uow_factory=shadow_uow,
            clock=FakeClock(current=datetime.now(UTC)),
        ),
        recorder=SqlComparisonRecorder(shadow_sf),
    )
    await feed.connect()
    try:
        await _insert_position(session_factory, position_id="e2e-manual", state="open", symbol="ETHUSDT")
        await lifecycle.handle_event(await _next_event(feed))

        async with session_factory() as s:  # the operator's raw SQL
            await s.execute(
                text("UPDATE positions SET state='closed', close_reason='manual' WHERE id='e2e-manual'"),
            )
            await s.commit()
        await lifecycle.handle_event(await _next_event(feed))

        async with shadow_sf() as s:
            reason = (
                await s.execute(text("SELECT close_reason FROM trades WHERE position_id='e2e-manual'"))
            ).scalar_one()
        assert reason == "manual"
    finally:
        await feed.close()
