"""HTTP-level tests for ``GET /api/v1/funding/snapshot``."""

from __future__ import annotations

from pathlib import Path

import pytest
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.presentation.router import funding_router
from api.tests.conftest import TEST_TOKEN


def test_snapshot_requires_auth(funding_client: TestClient) -> None:
    resp = funding_client.get("/api/v1/funding/snapshot")
    assert resp.status_code == 401


def test_snapshot_returns_items(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"items", "total"}
    assert body["total"] >= 1
    assert body["total"] == len(body["items"])

    item_keys = set(body["items"][0].keys())
    assert item_keys == {
        "timestamp",
        "symbol",
        "exchange",
        "rate",
        "rate_8h",
        "interval_hours",
        "predicted_rate",
        "avg_3d_apr",
        "samples_3d",
    }


def test_snapshot_filter_by_symbol(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"symbols": "BTCUSDT"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert all(item["symbol"] == "BTCUSDT" for item in body["items"])
    # Conftest seeds BTCUSDT on two venues - both should be present.
    assert {item["exchange"] for item in body["items"]} >= {"binance", "hyperliquid"}


def test_snapshot_filter_by_exchange(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"exchanges": "hyperliquid"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert {item["exchange"] for item in body["items"]} == {"hyperliquid"}


def test_snapshot_filter_combines_symbols_and_exchanges(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"symbols": "ETHUSDT", "exchanges": "okx"},
    )
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["symbol"] == "ETHUSDT"
    assert body["items"][0]["exchange"] == "okx"


def test_snapshot_unknown_symbol_returns_empty(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"symbols": "NEVERHEARDOF"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"items": [], "total": 0}


def test_snapshot_response_forbids_unknown_fields(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Pydantic ``extra='forbid'`` keeps the contract tight; verifies envelope shape."""
    resp = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    body = resp.json()
    # Response model forbids extras -> shape is exactly these two keys.
    assert set(body.keys()) == {"items", "total"}


def test_snapshot_503_when_dataset_missing(tmp_path: Path) -> None:
    """Reader bubbles DataUnavailableError -> 503."""
    settings = ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        funding_path=tmp_path / "does-not-exist",
    )

    def _register(app: FastAPI, _container: AsyncContainer) -> None:
        app.include_router(funding_router)

    app = create_app(
        settings,
        view_registrars=[_register],
        extra_providers=[FundingViewProvider()],
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(
            "/api/v1/funding/snapshot",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    assert resp.status_code == 503
    assert resp.json()["code"] == "data_unavailable"


def test_snapshot_avg_3d_apr_consistent_across_venues(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    items = {(it["symbol"], it["exchange"]): it for it in resp.json()["items"]}

    # Conftest: 9 records for (BTCUSDT, binance) at rate_8h=0.0002 -> 0.0002 * 3 * 365.
    btc_binance = items[("BTCUSDT", "binance")]
    assert btc_binance["samples_3d"] == 9
    assert btc_binance["avg_3d_apr"] == pytest.approx(0.0002 * 3.0 * 365.0)

    # 6 records for (BTCUSDT, hyperliquid) at rate_8h=0.0008.
    btc_hl = items[("BTCUSDT", "hyperliquid")]
    assert btc_hl["samples_3d"] == 6
    assert btc_hl["avg_3d_apr"] == pytest.approx(0.0008 * 3.0 * 365.0)
