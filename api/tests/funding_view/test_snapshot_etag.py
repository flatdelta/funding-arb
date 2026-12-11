"""HTTP-level tests for the ETag / Last-Modified / 304 contract on ``GET /api/v1/funding/snapshot``."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest
from dishka import AsyncContainer, Provider, Scope, provide
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.infrastructure.parquet_funding_reader import ParquetFundingReader
from api.funding_view.presentation.router import funding_router
from api.tests.conftest import TEST_TOKEN
from api.tests.funding_view.conftest import _seed_records
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


class _NoCacheProvider(Provider):
    """DI provider that wires a ``GetFundingSnapshotInteractor`` without a SnapshotCache."""

    scope = Scope.APP

    def __init__(self, funding_path: Path) -> None:
        super().__init__()
        self._funding_path = funding_path

    @provide
    def reader(self) -> ParquetFundingReader:
        return ParquetFundingReader(self._funding_path)

    @provide
    def interactor(self, reader: ParquetFundingReader) -> GetFundingSnapshotInteractor:
        return GetFundingSnapshotInteractor(reader, cache=None)


def test_response_includes_etag_and_last_modified(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    assert resp.status_code == 200
    etag = resp.headers["ETag"]
    assert etag.startswith('W/"') and etag.endswith('"')
    inner = etag[3:-1]
    assert len(inner) == 16 and all(c in "0123456789abcdef" for c in inner)
    # Last-Modified is parseable as a UTC datetime.
    parsed = parsedate_to_datetime(resp.headers["Last-Modified"])
    assert parsed.tzinfo is not None


def test_if_none_match_match_returns_304_with_etag_and_no_body(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    first = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    assert first.status_code == 200
    etag = first.headers["ETag"]

    second = funding_client.get(
        "/api/v1/funding/snapshot",
        headers={**auth_headers, "If-None-Match": etag},
    )
    assert second.status_code == 304
    assert second.headers["ETag"] == etag
    assert "last-modified" not in {k.lower() for k in second.headers}
    assert second.content == b""


def test_if_none_match_mismatch_returns_full_body(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers={**auth_headers, "If-None-Match": 'W/"deadbeefdeadbeef"'},
    )
    assert resp.status_code == 200
    assert resp.json()["total"] >= 1


def test_etag_changes_with_symbol_filter(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp_all = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    resp_btc = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"symbols": "BTCUSDT"},
    )
    assert resp_all.headers["ETag"] != resp_btc.headers["ETag"]


def test_etag_changes_with_exchange_filter(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp_all = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    resp_hl = funding_client.get(
        "/api/v1/funding/snapshot",
        headers=auth_headers,
        params={"exchanges": "hyperliquid"},
    )
    assert resp_all.headers["ETag"] != resp_hl.headers["ETag"]


def test_if_none_match_for_filter_does_not_match_unfiltered_etag(
    funding_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """A client with the unfiltered ETag must not receive 304 when it requests a filtered variant -
    different ETag, different cache entry.
    """
    unfiltered = funding_client.get("/api/v1/funding/snapshot", headers=auth_headers)
    etag_unfiltered = unfiltered.headers["ETag"]
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers={**auth_headers, "If-None-Match": etag_unfiltered},
        params={"symbols": "BTCUSDT"},
    )
    assert resp.status_code == 200


@pytest.mark.parametrize("if_none_match", ['"unquoted"', "garbage", ""])
def test_malformed_if_none_match_returns_200(
    funding_client: TestClient,
    auth_headers: dict[str, str],
    if_none_match: str,
) -> None:
    """Non-matching / malformed ``If-None-Match`` falls through to 200 - no 5xx, no 412."""
    resp = funding_client.get(
        "/api/v1/funding/snapshot",
        headers={**auth_headers, "If-None-Match": if_none_match},
    )
    assert resp.status_code == 200


def test_no_etag_emitted_when_interactor_has_no_cache(tmp_path: Path) -> None:
    """If the interactor is wired without a SnapshotCache the route still serves the response - just
    without an ETag.
    """
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_funding_rates(_seed_records(datetime.now(UTC)))
    funding_path = tmp_path / FUNDING_RATES_DIRNAME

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
        extra_providers=[_NoCacheProvider(funding_path)],
    )
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/funding/snapshot",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    assert resp.status_code == 200
    assert "etag" not in {k.lower() for k in resp.headers}
    # Last-Modified is unaffected - it's derived from the response data, not
    # from the cache.
    assert "last-modified" in {k.lower() for k in resp.headers}


def test_no_etag_when_dataset_missing(tmp_path: Path) -> None:
    """503 path skips ETag entirely - no header to mislead clients."""
    settings = ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        cors_origins="",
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
    assert "etag" not in {k.lower() for k in resp.headers}
