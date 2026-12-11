"""Single shared secret loaded from ApiSettings.bearer_token. Skips ``/api/v1/_alive`` so liveness
probes work without a token.
"""

from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


_HEADER = "Authorization"
_PREFIX = "Bearer "
_SKIP_PATHS = frozenset({"/api/v1/_alive"})


class BearerAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: object, expected_token: str) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._expected = expected_token

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path in _SKIP_PATHS:
            return await call_next(request)

        header = request.headers.get(_HEADER, "")
        if not header.startswith(_PREFIX):
            return _unauthorized("missing_auth", "missing or malformed Authorization header", request)

        token = header[len(_PREFIX) :]
        if not hmac.compare_digest(token, self._expected):
            return _unauthorized("invalid_auth", "invalid bearer token", request)

        return await call_next(request)


def _unauthorized(code: str, message: str, request: Request) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=401,
        content={"error": message, "code": code, "request_id": request_id},
    )
