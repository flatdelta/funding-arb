"""Programmatic alembic Config for the treasury migration chain."""

from __future__ import annotations

from alembic.config import Config


_SCRIPT_LOCATION = "treasury/infrastructure/persistence/migrations"


def build_alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", _SCRIPT_LOCATION)
    cfg.set_main_option("prepend_sys_path", ".")
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg
