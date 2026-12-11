"""TimingMiddleware: emit ``Server-Timing`` header and per-request structured log for every HTTP
request.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware


log = structlog.get_logger()


class TimingMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Routes write per-stage timings here before returning. Always init so
        # handlers can append without a None-check.
        request.state.server_timing = {}
        start = time.monotonic()
        response = await call_next(request)
        total_ms = (time.monotonic() - start) * 1000.0

        stages: dict[str, float] = request.state.server_timing
        parts = [f"total;dur={total_ms:.1f}"]
        for name, ms in stages.items():
            parts.append(f"{name};dur={ms:.1f}")
        response.headers["Server-Timing"] = ", ".join(parts)

        log.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=round(total_ms, 2),
            stages=dict(stages) if stages else None,
        )
        return response
