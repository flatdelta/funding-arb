"""TimingMiddleware - Server-Timing header + per-request structured log."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog
from dishka import AsyncContainer
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.presentation.router import funding_router
from api.tests.conftest import TEST_TOKEN
from api.tests.funding_view.conftest import _seed_records
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def timing_client() -> Iterator[TestClient]:
    settings = ApiSettings(bearer_token=SecretStr(TEST_TOKEN), cors_origins="")
    app = create_app(settings)

    @app.get("/_test/echo")
    def _echo() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/_test/staged")
    def _staged(request: Request) -> dict[str, str]:
        # A route that populates server_timing - exercises the merge path.
        request.state.server_timing["work"] = 12.3
        request.state.server_timing["serialize"] = 4.5
        return {"ok": "yes"}

    with TestClient(app) as client:
        yield client


def test_server_timing_header_contains_total(timing_client: TestClient) -> None:
    resp = timing_client.get("/_test/echo", headers=_auth())
    assert resp.status_code == 200
    timing = resp.headers.get("server-timing")
    assert timing is not None
    assert timing.split(",")[0].strip().startswith("total;dur=")


def test_server_timing_header_includes_route_stages(
    timing_client: TestClient,
) -> None:
    resp = timing_client.get("/_test/staged", headers=_auth())
    assert resp.status_code == 200
    timing = resp.headers.get("server-timing", "")
    parts = [p.strip() for p in timing.split(",")]
    # ``total`` first, then route-supplied stages in insertion order.
    assert parts[0].startswith("total;dur=")
    assert "work;dur=12.3" in parts
    assert "serialize;dur=4.5" in parts


def test_server_timing_header_set_on_unauthorized_response(
    timing_client: TestClient,
) -> None:
    """Bearer-auth's 401 short-circuits the route, but the response still flows back through
    TimingMiddleware - header must be present.
    """
    resp = timing_client.get("/_test/echo")  # no Authorization header
    assert resp.status_code == 401
    assert resp.headers.get("server-timing", "").startswith("total;dur=")


def test_request_log_emitted_with_route_metadata(
    timing_client: TestClient,
) -> None:
    """The structured log line must carry method/path/status/duration so a one-hour log slice can be
    aggregated to p50/p95/p99 with jq.
    """
    with structlog.testing.capture_logs() as captured:
        resp = timing_client.get("/_test/staged", headers=_auth())
    assert resp.status_code == 200

    [event] = [e for e in captured if e.get("event") == "http_request"]
    assert event["method"] == "GET"
    assert event["path"] == "/_test/staged"
    assert event["status"] == 200
    assert isinstance(event["duration_ms"], float)
    assert event["duration_ms"] >= 0
    assert event["stages"] == {"work": 12.3, "serialize": 4.5}


def test_request_log_omits_stages_when_route_writes_none(
    timing_client: TestClient,
) -> None:
    with structlog.testing.capture_logs() as captured:
        timing_client.get("/_test/echo", headers=_auth())
    [event] = [e for e in captured if e.get("event") == "http_request"]
    assert event["stages"] is None


def test_snapshot_route_populates_interactor_and_serialize_stages() -> None:
    """E2E: the funding-snapshot route writes ``interactor`` + ``serialize`` stages, so dashboards see
    the breakdown directly in DevTools.
    """
    with tempfile.TemporaryDirectory() as tmp:
        writer = ParquetMarketDataWriter(tmp)
        writer.initialize()
        writer.append_funding_rates(_seed_records(datetime.now(UTC)))
        funding_path = Path(tmp) / FUNDING_RATES_DIRNAME

        settings = ApiSettings(
            bearer_token=SecretStr(TEST_TOKEN),
            cors_origins="",
            funding_path=funding_path,
        )

        def _register(app: FastAPI, _container: AsyncContainer) -> None:
            app.include_router(funding_router)

        app = create_app(
            settings,
            view_registrars=[_register],
            extra_providers=[FundingViewProvider()],
        )
        with TestClient(app) as client:
            resp = client.get("/api/v1/funding/snapshot", headers=_auth())

    assert resp.status_code == 200
    timing = resp.headers.get("server-timing", "")
    stages = {p.split(";")[0].strip() for p in timing.split(",")}
    assert {"total", "interactor", "serialize"} <= stages
