"""Treasury schema tooling.

The treasury executor and its money rails are not part of this repository.
What is here: the capital model, the persistence schema, the funding-intent
contract the bot writes to, and the simulated treasury the dry-run bot uses.
This entry point applies the treasury schema so those tables exist.

    python -m treasury migrate
"""

from __future__ import annotations

import os

import click


@click.group()
def cli() -> None:
    """Treasury schema tooling."""


@cli.command()
def migrate() -> None:
    """Apply treasury alembic migrations (treasury_* tables + version table)."""
    from alembic import command

    from treasury.infrastructure.persistence.alembic_config import build_alembic_config

    url = os.environ.get("TREASURY_DATABASE_URL")
    if not url:
        raise SystemExit("TREASURY_DATABASE_URL is not set")
    command.upgrade(build_alembic_config(url), "head")
    click.echo("treasury migrations applied")


if __name__ == "__main__":
    cli()
