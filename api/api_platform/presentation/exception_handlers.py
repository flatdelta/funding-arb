"""Maps application errors and unhandled exceptions to JSON envelope responses."""

from __future__ import annotations

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from api.api_platform.application.errors import ApiError


log = structlog.get_logger()


def _envelope(message: str, code: str, request: Request) -> dict[str, object]:
    return {
        "error": message,
        "code": code,
        "request_id": getattr(request.state, "request_id", None),
    }


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        log.warning("api_error", code=exc.code, message=exc.message)
        return JSONResponse(
            status_code=exc.http_status,
            content=_envelope(exc.message, exc.code, request),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                **_envelope("validation failed", "validation_failed", request),
                "errors": exc.errors(),
            },
        )

    @app.exception_handler(HTTPException)
    async def _handle_http(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(  # pragma: no cover - exercised end-to-end via api/tests
            status_code=exc.status_code,
            content=_envelope(str(exc.detail), f"http_{exc.status_code}", request),
        )

    @app.exception_handler(Exception)
    async def _handle_unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled_exception", exc_type=type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content=_envelope("internal server error", "internal_error", request),
        )
