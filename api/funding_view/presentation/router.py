"""Funding-view HTTP router - query-only endpoints."""

from __future__ import annotations

import time
from datetime import UTC
from email.utils import format_datetime
from typing import Annotated

import orjson
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query, Request, Response

from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.presentation.dtos import FundingSnapshotResponse


funding_router = APIRouter(prefix="/api/v1/funding", tags=["funding"])


_AVG_WINDOW_HOURS = 72


@funding_router.get("/snapshot", response_model=FundingSnapshotResponse)
@inject
async def get_snapshot(
    request: Request,
    interactor: FromDishka[GetFundingSnapshotInteractor],
    symbols: Annotated[list[str] | None, Query()] = None,
    exchanges: Annotated[list[str] | None, Query()] = None,
) -> Response:
    # Bypass response_model validation: building 1802 ``FundingSnapshotItem``
    # instances + a wrapping ``FundingSnapshotResponse`` and re-running Pydantic
    # dumps costs ~3.5 ms per request on a typical snapshot. Streaming straight
    # from dataclasses through orjson is ~7x faster (~0.5 ms) and produces
    # output indistinguishable from the response_model path.
    snapshot_id = interactor.current_id(
        symbols=symbols,
        exchanges=exchanges,
        avg_window_hours=_AVG_WINDOW_HOURS,
    )
    etag = f'W/"{snapshot_id}"' if snapshot_id is not None else None

    if etag is not None and request.headers.get("if-none-match") == etag:
        request.state.server_timing["interactor"] = 0.0
        request.state.server_timing["serialize"] = 0.0
        return Response(status_code=304, headers={"ETag": etag})

    t0 = time.monotonic()
    views = interactor.execute(symbols=symbols, exchanges=exchanges)
    interactor_ms = (time.monotonic() - t0) * 1000.0

    t1 = time.monotonic()
    items = [
        {
            "timestamp": v.timestamp,
            "symbol": v.symbol,
            "exchange": v.exchange,
            "rate": v.rate,
            "rate_8h": v.rate_8h,
            "interval_hours": v.interval_hours,
            "predicted_rate": v.predicted_rate,
            "avg_3d_apr": v.avg_3d_apr,
            "samples_3d": v.samples_3d,
        }
        for v in views
    ]
    body = orjson.dumps({"items": items, "total": len(items)})
    serialize_ms = (time.monotonic() - t1) * 1000.0

    request.state.server_timing["interactor"] = interactor_ms
    request.state.server_timing["serialize"] = serialize_ms

    headers: dict[str, str] = {}
    if etag is not None:
        headers["ETag"] = etag
    last_modified = max((v.timestamp for v in views), default=None)
    if last_modified is not None:
        # RFC 7231 IMF-fixdate. Polars schemas can yield naive or non-UTC
        # tzinfo depending on how the writer set up the column; normalise to
        # UTC explicitly so ``format_datetime`` accepts ``usegmt``.
        ts = last_modified.replace(tzinfo=UTC) if last_modified.tzinfo is None else last_modified.astimezone(UTC)
        headers["Last-Modified"] = format_datetime(ts, usegmt=True)

    return Response(content=body, media_type="application/json", headers=headers)
