"""Common response DTOs reused by all view-modules."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict


def money(d: Decimal) -> str:
    """Serialize money for the wire: fixed-point string, never a float."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class ApiResponseBase(BaseModel):
    """Base for all API response models. Forbids unknown fields to prevent leaks."""

    model_config = ConfigDict(extra="forbid")


class ErrorResponse(ApiResponseBase):
    error: str
    code: str
    request_id: str | None = None


class PaginatedResponse[T](ApiResponseBase):
    items: list[T]
    total: int
    limit: int
    offset: int
