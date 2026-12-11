"""Treasury's own SQLAlchemy declarative base."""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Treasury declarative base. The treasury alembic env scans its subclasses."""
