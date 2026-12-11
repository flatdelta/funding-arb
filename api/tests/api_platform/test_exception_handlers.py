"""Exception -> JSON envelope mapping."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.errors import (
    DataUnavailableError,
    EntityNotFoundError,
    ValidationFailedError,
)
from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app


@pytest.fixture
def app_with_failing_route(settings: ApiSettings) -> FastAPI:
    """App with extra debug routes that raise on demand."""

    def _register(app: FastAPI, _container: object) -> None:
        @app.get("/api/v1/_test/raise/not_found")
        async def _not_found() -> dict[str, str]:
            raise EntityNotFoundError("position 42 not found")

        @app.get("/api/v1/_test/raise/data_unavailable")
        async def _unavail() -> dict[str, str]:
            raise DataUnavailableError("csv missing")

        @app.get("/api/v1/_test/raise/validation")
        async def _bad_input() -> dict[str, str]:
            raise ValidationFailedError("from > to")

        @app.get("/api/v1/_test/raise/runtime")
        async def _crash() -> dict[str, str]:
            raise RuntimeError("boom")

    return create_app(settings, view_registrars=[_register])


@pytest.fixture
def crashy_client(app_with_failing_route: FastAPI) -> TestClient:
    # raise_server_exceptions=False so the JSON envelope from our handler is
    # visible to the test instead of TestClient re-raising the exception.
    return TestClient(app_with_failing_route, raise_server_exceptions=False)


def test_entity_not_found_returns_404(
    crashy_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = crashy_client.get("/api/v1/_test/raise/not_found", headers=auth_headers)
    assert resp.status_code == 404
    body = resp.json()
    assert body["code"] == "not_found"
    assert "position 42" in body["error"]


def test_data_unavailable_returns_503(
    crashy_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = crashy_client.get("/api/v1/_test/raise/data_unavailable", headers=auth_headers)
    assert resp.status_code == 503
    assert resp.json()["code"] == "data_unavailable"


def test_validation_failed_returns_422(
    crashy_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = crashy_client.get("/api/v1/_test/raise/validation", headers=auth_headers)
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_failed"


def test_unhandled_exception_returns_500_with_envelope(
    crashy_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = crashy_client.get("/api/v1/_test/raise/runtime", headers=auth_headers)
    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == "internal_error"
    # No traceback / runtime details leak
    assert "boom" not in body["error"].lower()
    assert "Traceback" not in str(body)


def test_request_id_in_error_envelope_when_supplied(
    crashy_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = crashy_client.get(
        "/api/v1/_test/raise/not_found",
        headers={**auth_headers, "X-Request-ID": "trace-xyz"},
    )
    assert resp.json()["request_id"] == "trace-xyz"


def test_settings_must_have_token() -> None:
    # Sanity: an ApiSettings without a token cannot be constructed.
    with pytest.raises(ValueError):
        ApiSettings(bearer_token=None)  # type: ignore[arg-type]


def test_secret_token_not_in_repr() -> None:
    s = ApiSettings(bearer_token=SecretStr("super-secret"))
    assert "super-secret" not in repr(s)
