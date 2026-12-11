"""Fixtures for treasury_view tests."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.api_platform.infrastructure.sqlalchemy_session import (
    build_read_only_engine,
    build_session_factory,
)
from api.treasury_view.infrastructure.treasury_reader import TreasuryReader
from treasury.infrastructure.persistence.alembic_config import build_alembic_config


_TREASURY_TABLES = (
    "treasury_capital_snapshots",
    "treasury_transfer_events",
    "treasury_transfers",
    "treasury_funding_intents",
    "treasury_rail_events",
    "treasury_dispatch_commands",
)


@pytest.fixture(scope="session")
def treasury_schema(postgres_url: str) -> str:
    from alembic import command

    command.upgrade(build_alembic_config(postgres_url), "head")
    return postgres_url


@pytest_asyncio.fixture
async def treasury_engine(treasury_schema: str) -> AsyncEngine:
    engine = build_read_only_engine(treasury_schema)
    async with engine.begin() as conn:
        for table in _TREASURY_TABLES:
            await conn.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE"))
    yield engine
    await engine.dispose()


@pytest.fixture
def treasury_reader(treasury_schema: str, treasury_engine: AsyncEngine) -> TreasuryReader:
    _ = treasury_engine  # schema + truncation side-effect
    return TreasuryReader(BotEngineRegistry({"live": treasury_schema}))


@pytest.fixture
def treasury_session_factory(treasury_engine: AsyncEngine):
    return build_session_factory(treasury_engine)
