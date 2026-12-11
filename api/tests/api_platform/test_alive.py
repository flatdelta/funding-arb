"""`/api/v1/_alive` - process liveness probe; bypasses auth."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_alive_returns_200_without_auth(client: TestClient) -> None:
    resp = client.get("/api/v1/_alive")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_alive_returns_request_id_header(client: TestClient) -> None:
    resp = client.get("/api/v1/_alive")
    assert "X-Request-ID" in resp.headers
    # uuid4 default is 36 chars (8-4-4-4-12)
    assert len(resp.headers["X-Request-ID"]) == 36


def test_alive_propagates_caller_request_id(client: TestClient) -> None:
    resp = client.get("/api/v1/_alive", headers={"X-Request-ID": "caller-supplied-id"})
    assert resp.headers["X-Request-ID"] == "caller-supplied-id"
