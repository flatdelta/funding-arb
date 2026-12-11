"""Shared test fixtures for the funding-API test suite."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app


TEST_TOKEN = "test-bearer-token-fixture"


@pytest.fixture
def settings() -> ApiSettings:
    # Pass cors_origins="" explicitly so the host's .env (which may set CORS
    # for the deployed API) doesn't leak into tests through pydantic-settings.
    return ApiSettings(bearer_token=SecretStr(TEST_TOKEN), cors_origins="")


@pytest.fixture
def app(settings: ApiSettings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}
