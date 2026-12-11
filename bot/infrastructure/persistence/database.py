"""Database plumbing: async engine + session factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def build_engine(url: str, *, echo: bool = False) -> AsyncEngine:
    """Build an async SQLAlchemy engine for Postgres (psycopg3)."""
    return create_async_engine(
        url,
        echo=echo,
        # Pool defaults tuned for a single-bot deployment: bot writes on
        # scan-tick (every few minutes), api reads on each HTTP request. 10
        # connections covers both with headroom; pre_ping survives idle
        # disconnects on long-lived bot processes.
        pool_size=10,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,  # recycle every 30min - survives PG idle-in-transaction kills
    )


def build_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Standard session factory with expire_on_commit=False."""
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def lifespan_engine(
    url: str, *, echo: bool = False
) -> AsyncIterator[AsyncEngine]:  # pragma: no cover - lifecycle helper for scripts; tests use sync engine factory
    """Context-managed engine for scripts and tests."""
    engine = build_engine(url, echo=echo)
    try:
        yield engine
    finally:
        await engine.dispose()
