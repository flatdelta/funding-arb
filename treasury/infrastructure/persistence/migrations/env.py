"""Alembic environment for the treasury bounded context."""

import os

from alembic import context
from sqlalchemy import create_engine, pool

from treasury.infrastructure.persistence.models import Base


config = context.config
target_metadata = Base.metadata
_VERSION_TABLE = "treasury_alembic_version"

raw_url = config.get_main_option("sqlalchemy.url") or os.getenv("DATABASE_URL", "")
sync_url = raw_url.replace("postgresql+asyncpg", "postgresql+psycopg")
config.set_main_option("sqlalchemy.url", sync_url)


def run_migrations_offline() -> None:
    context.configure(
        url=sync_url,
        target_metadata=target_metadata,
        version_table=_VERSION_TABLE,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(sync_url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table=_VERSION_TABLE,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
