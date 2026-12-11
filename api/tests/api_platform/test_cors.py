"""CORS middleware behaviour - only attached when origins are configured."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.tests.conftest import TEST_TOKEN


@pytest.fixture
def cors_client() -> Iterator[TestClient]:
    settings = ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        cors_origins="https://dashboard.example.com,https://localhost:5173",
    )
    with TestClient(create_app(settings)) as c:
        yield c


def test_preflight_allows_configured_origin(cors_client: TestClient) -> None:
    resp = cors_client.options(
        "/api/v1/_alive",
        headers={
            "Origin": "https://dashboard.example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "https://dashboard.example.com"
    assert "GET" in resp.headers["access-control-allow-methods"]


def test_preflight_rejects_unknown_origin(cors_client: TestClient) -> None:
    resp = cors_client.options(
        "/api/v1/_alive",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    # Starlette returns 400 when origin doesn't match the allow-list.
    assert resp.status_code == 400
    assert "access-control-allow-origin" not in {k.lower() for k in resp.headers}


def test_simple_request_includes_cors_header_for_known_origin(
    cors_client: TestClient,
) -> None:
    resp = cors_client.get(
        "/api/v1/_alive",
        headers={"Origin": "https://dashboard.example.com"},
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "https://dashboard.example.com"


def test_no_cors_middleware_when_origins_empty(client: TestClient) -> None:
    """Default settings (cors_origins='') - no CORS headers in responses."""
    resp = client.get(
        "/api/v1/_alive",
        headers={"Origin": "https://dashboard.example.com"},
    )
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in resp.headers}
