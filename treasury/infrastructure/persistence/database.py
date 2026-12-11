"""Async engine + session factory for the treasury ledger."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def build_ledger_engine(url: str, *, echo: bool = False) -> AsyncEngine:
    """Async engine pinned to SERIALIZABLE for ledger write transactions."""
    return create_async_engine(
        url,
        echo=echo,
        isolation_level="SERIALIZABLE",
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
