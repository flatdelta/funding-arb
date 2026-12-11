"""Application-layer exceptions, mapped to HTTP responses by exception_handlers."""

from __future__ import annotations


class ApiError(Exception):
    """Base for application errors raised by interactors."""

    code: str = "internal_error"
    http_status: int = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class EntityNotFoundError(ApiError):
    code = "not_found"
    http_status = 404


class DataUnavailableError(ApiError):
    code = "data_unavailable"
    http_status = 503


class ValidationFailedError(ApiError):
    code = "validation_failed"
    http_status = 422


class ModeNotConfiguredError(ApiError):
    """Raised when a route requests a mode (live/dry_run/testnet) that this API instance was not
    configured to serve. Maps to 404 - from the consumer's viewpoint that bot is "not deployed
    here".
    """

    code = "mode_not_configured"
    http_status = 404
