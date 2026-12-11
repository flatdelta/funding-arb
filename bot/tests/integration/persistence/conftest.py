"""Integration test conftest: Postgres testcontainer, schema applied once via alembic, tables truncated
between tests for isolation.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from bot.infrastructure.persistence.database import build_engine, build_session_factory
from bot.infrastructure.persistence.models import Base
from bot.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

# Reuse the FakeEventBus from unit-test fakes - it's good enough for
# integration tests too.
from bot.tests.unit.application._fakes.ports import FakeEventBus


@pytest_asyncio.fixture(scope="session")
async def _session_engine(postgres_url: str):
    # Schema is set up by the repo-root postgres_url fixture via alembic.
    eng = build_engine(postgres_url)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def engine(_session_engine: AsyncEngine):
    """Per-test engine handle with all mapped tables truncated upfront."""
    table_names = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    async with _session_engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))
    yield _session_engine


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(engine)


@pytest.fixture
def event_bus() -> FakeEventBus:
    return FakeEventBus()


@pytest.fixture
def uow_factory(session_factory, event_bus):
    """Returns a callable `() -> SqlAlchemyUnitOfWork`."""

    def _factory():
        return SqlAlchemyUnitOfWork(
            session_factory=session_factory,
            event_bus=event_bus,
        )

    return _factory
