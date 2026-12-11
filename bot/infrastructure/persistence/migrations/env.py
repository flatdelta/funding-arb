"""Alembic environment - sync engine over psycopg3."""

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection

from bot.infrastructure.persistence.models import Base


config = context.config

if config.config_file_name:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# URL: env var first, alembic.ini fallback
raw_url = os.getenv(
    "DATABASE_URL",
    config.get_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://funding_bot:funding_bot@localhost:5432/funding_bot",  # pragma: allowlist secret
    ),
)
# psycopg3 supports both sync and async over the same `postgresql+psycopg://`
# URL - alembic uses sync. Strip async-only suffixes if present.
sync_url = raw_url.replace("postgresql+asyncpg", "postgresql+psycopg")
config.set_main_option("sqlalchemy.url", sync_url)


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    from sqlalchemy import create_engine

    url = config.get_main_option("sqlalchemy.url")
    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        do_run_migrations(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
