from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_protected_endpoint_rejects_missing_token(client: TestClient) -> None:
    # OpenAPI route is protected; alive is the only skip path.
    resp = client.get("/api/v1/_openapi.json")
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] == "missing_auth"
    assert "request_id" in body


def test_protected_endpoint_rejects_invalid_token(client: TestClient) -> None:
    resp = client.get(
        "/api/v1/_openapi.json",
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_auth"


def test_protected_endpoint_rejects_malformed_header(client: TestClient) -> None:
    resp = client.get(
        "/api/v1/_openapi.json",
        headers={"Authorization": "Token foo"},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "missing_auth"


def test_protected_endpoint_accepts_valid_token(
    client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = client.get("/api/v1/_openapi.json", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["openapi"]


def test_alive_skips_auth(client: TestClient) -> None:
    resp = client.get("/api/v1/_alive")  # no auth header
    assert resp.status_code == 200


def test_unauthorised_response_carries_request_id(client: TestClient) -> None:
    resp = client.get(
        "/api/v1/_openapi.json",
        headers={"X-Request-ID": "abc-123"},
    )
    assert resp.status_code == 401
    assert resp.headers["X-Request-ID"] == "abc-123"
    assert resp.json()["request_id"] == "abc-123"


def test_unauthorised_does_not_leak_traceback(client: TestClient, app: FastAPI) -> None:
    resp = client.get("/api/v1/_openapi.json")
    body = resp.json()
    # only the documented envelope keys
    assert set(body.keys()) == {"error", "code", "request_id"}
    assert app  # silence unused-fixture lint; presence proves DI wired
