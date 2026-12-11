"""Closed enum of error categories surfaced through the heartbeat."""

from __future__ import annotations

from enum import StrEnum


class ErrorCategory(StrEnum):
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    VALIDATION = "validation"
    GENERIC = "generic"
