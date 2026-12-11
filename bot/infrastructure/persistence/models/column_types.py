"""Custom column types for cross-backend Decimal fidelity."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import String, TypeDecorator
from sqlalchemy.types import Numeric


class DecimalString(TypeDecorator):
    """Decimal stored as TEXT on SQLite, NUMERIC elsewhere."""

    impl = String
    cache_ok = True

    def __init__(self, precision: int = 38, scale: int = 18) -> None:
        # We don't actually use precision/scale at the DB level (it's TEXT),
        # but keep them as documentation and for potential Postgres migration.
        super().__init__()
        self.precision = precision
        self.scale = scale

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(64))
        # On Postgres / MySQL use native Numeric for indexing + aggregation.
        return dialect.type_descriptor(Numeric(self.precision, self.scale))

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        if dialect.name == "sqlite":
            return str(value)
        return str(value) if value is not None else None

    def process_result_value(self, value: Any, dialect: Any) -> Decimal | None:
        if value is None:
            return None
        if dialect.name == "sqlite":
            return Decimal(value)
        # Postgres returns Decimal natively from Numeric columns.
        if not isinstance(value, Decimal):
            return Decimal(str(value))
        return value
