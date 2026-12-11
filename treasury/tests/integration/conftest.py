"""Integration fixtures: Postgres testcontainer with schema via treasury alembic."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from treasury.infrastructure.persistence.alembic_config import build_alembic_config
from treasury.infrastructure.persistence.database import build_ledger_engine, build_session_factory
from treasury.infrastructure.persistence.models import Base
from treasury.infrastructure.persistence.repositories.transfer_repository import (
    SqlAlchemyTransferRepository,
)


@pytest.fixture(scope="session")
def treasury_postgres_url() -> Iterator[str]:
    from alembic import command
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine", driver="psycopg") as container:
        url = container.get_connection_url()
        command.upgrade(build_alembic_config(url), "head")
        yield url


@pytest_asyncio.fixture
async def engine(treasury_postgres_url: str):
    eng = build_ledger_engine(treasury_postgres_url)
    table_names = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    async with eng.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))
    yield eng
    await eng.dispose()


@pytest.fixture
def session_factory(engine):
    return build_session_factory(engine)


@pytest.fixture
def ledger_repo(session_factory) -> SqlAlchemyTransferRepository:
    return SqlAlchemyTransferRepository(session_factory)


@pytest.fixture
def fresh_repo(engine) -> SqlAlchemyTransferRepository:
    # a second repo on a fresh session factory - simulates a process restart
    # reattaching to the same database.
    return SqlAlchemyTransferRepository(build_session_factory(engine))
