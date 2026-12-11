"""Repo-root conftest - shared test infrastructure."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


def _migrate_to_head(database_url: str) -> None:
    """Apply ``alembic upgrade head`` against ``database_url``."""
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


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """SQLAlchemy URL pointing at a session-scoped Postgres testcontainer."""
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine", driver="psycopg") as container:
        url = container.get_connection_url()
        _migrate_to_head(url)
        yield url
