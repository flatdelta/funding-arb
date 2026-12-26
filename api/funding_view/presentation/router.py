"""Funding-view HTTP router - query-only endpoints."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC
from email.utils import format_datetime
from typing import Annotated, Any

import orjson
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query, Request, Response

from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.application.interactors.get_spreads import GetSpreadsInteractor
from api.funding_view.application.interactors.get_venue_coverage import GetVenueCoverageInteractor
from api.funding_view.domain.spreads import SpreadRow
from api.funding_view.presentation.dtos import (
    FundingSnapshotResponse,
    SpreadsResponse,
    VenueCoverageItem,
    VenueCoverageResponse,
)


funding_router = APIRouter(prefix="/api/v1/funding", tags=["funding"])
# On its own router: the local dashboard serves these endpoints and not the rest.
spreads_router = APIRouter(prefix="/api/v1/funding", tags=["funding"])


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


@spreads_router.get("/spreads", response_model=SpreadsResponse)
@inject
async def get_spreads(
    interactor: FromDishka[GetSpreadsInteractor],
    exchanges: Annotated[list[str] | None, Query()] = None,
    dex_to_cex_only: Annotated[bool, Query()] = False,
) -> Response:
    """The widest funding spread per symbol, over the venues asked for."""
    report = await asyncio.to_thread(interactor.execute, exchanges, dex_to_cex_only=dex_to_cex_only)
    body = orjson.dumps(
        {
            "items": [_spread_item(row) for row in report.rows],
            "total": len(report.rows),
            "exchanges": report.exchanges,
            "updated_at": report.updated_at,
            "history_hours": report.history_hours,
            "required_history_hours": report.required_history_hours,
            "stale_rates": report.stale_rates,
            "price_mismatches": report.price_mismatches,
        }
    )
    return Response(content=body, media_type="application/json")


@spreads_router.get("/venues", response_model=VenueCoverageResponse)
@inject
async def get_venue_coverage(interactor: FromDishka[GetVenueCoverageInteractor]) -> VenueCoverageResponse:
    """Markets, prices and history collected from each venue."""
    coverage = await asyncio.to_thread(interactor.execute)
    return VenueCoverageResponse(items=[VenueCoverageItem.from_view(v) for v in coverage])


def _spread_item(row: SpreadRow) -> dict[str, Any]:
    return {
        "symbol": row.symbol,
        "long_exchange": row.long.exchange,
        "short_exchange": row.short.exchange,
        "spread_8h": row.spread_8h,
        "avg_spread_8h": row.avg_spread_8h,
        "price_gap": row.price_gap,
        "round_trip_fee": row.round_trip_fee,
        "hours_to_cover_fees": row.hours_to_cover_fees,
        "venues": [
            {
                "exchange": q.venue.exchange,
                "is_dex": q.venue.is_dex,
                "rate_8h": q.venue.rate_8h,
                "avg_rate_8h": q.venue.avg_rate_8h,
                "interval_hours": q.venue.interval_hours,
                "price": q.venue.price,
                "taker_fee": q.venue.taker_fee,
                "timestamp": q.venue.timestamp,
                "same_price": q.same_price,
            }
            for q in row.venues
        ],
    }
