"""GZipMiddleware wiring - verify large bodies are compressed end-to-end."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.tests.conftest import TEST_TOKEN


# Body sized comfortably above the 500-byte threshold so ``minimum_size`` can't
# accidentally suppress compression in the test.
_BIG_PAYLOAD = "x" * 4096


@pytest.fixture
def gzip_client() -> Iterator[TestClient]:
    settings = ApiSettings(bearer_token=SecretStr(TEST_TOKEN), cors_origins="")
    app = create_app(settings)

    @app.get("/_test/big")
    def _big() -> dict[str, str]:
        return {"data": _BIG_PAYLOAD}

    with TestClient(app) as client:
        yield client


def test_response_is_gzipped_when_client_accepts(gzip_client: TestClient) -> None:
    resp = gzip_client.get(
        "/_test/big",
        headers={
            "Authorization": f"Bearer {TEST_TOKEN}",
            "Accept-Encoding": "gzip",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    # httpx auto-decodes gzip - body still parses to the original payload.
    assert resp.json() == {"data": _BIG_PAYLOAD}


def test_response_is_not_gzipped_when_client_does_not_accept(
    gzip_client: TestClient,
) -> None:
    resp = gzip_client.get(
        "/_test/big",
        headers={
            "Authorization": f"Bearer {TEST_TOKEN}",
            "Accept-Encoding": "identity",
        },
    )
    assert resp.status_code == 200
    assert "content-encoding" not in {k.lower() for k in resp.headers}
