"""Shared fixtures for funding_view tests - synthetic parquet via the real daemon writer."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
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
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


def _seed_records(now: datetime) -> list[FundingRateRecord]:
    """Two pairs across multiple intervals over the last 72h plus one stale record."""
    stale = [
        # Outside 72h window - must not influence avg_3d_apr.
        FundingRateRecord(
            timestamp=now - timedelta(hours=120),
            symbol="BTCUSDT",
            exchange="binance",
            rate=0.0001,
            rate_8h=0.0001,
            interval_hours=8,
            predicted_rate=0.00012,
        ),
    ]
    # 9 fresh records for (BTCUSDT, binance) - 1 record / 8h, all comfortably
    # inside the 72h window (1h slack so clock drift between seed write and
    # endpoint hit can't push the oldest sample over the cutoff).
    btc_binance = [
        FundingRateRecord(
            timestamp=now - timedelta(hours=71 - i * 8),
            symbol="BTCUSDT",
            exchange="binance",
            rate=0.0002,
            rate_8h=0.0002,
            interval_hours=8,
            predicted_rate=0.00022 if i == 8 else None,
        )
        for i in range(9)
    ]
    # 6 records for (BTCUSDT, hyperliquid) - hourly venue, rates differ so spread is non-zero.
    btc_hl = [
        FundingRateRecord(
            timestamp=now - timedelta(hours=24 - i * 4),
            symbol="BTCUSDT",
            exchange="hyperliquid",
            rate=0.0001,
            rate_8h=0.0008,
            interval_hours=1,
            predicted_rate=None,
        )
        for i in range(6)
    ]
    # 3 records for a different symbol so filter tests have something to exclude.
    eth_okx = [
        FundingRateRecord(
            timestamp=now - timedelta(hours=24 - i * 8),
            symbol="ETHUSDT",
            exchange="okx",
            rate=0.00005,
            rate_8h=0.00005,
            interval_hours=8,
            predicted_rate=None,
        )
        for i in range(3)
    ]
    return [*stale, *btc_binance, *btc_hl, *eth_okx]


@pytest.fixture
def funding_dataset(tmp_path: Path) -> Path:
    """Write a deterministic parquet dataset via data_daemon's real writer."""
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_funding_rates(_seed_records(datetime.now(UTC)))
    return tmp_path / FUNDING_RATES_DIRNAME


@pytest.fixture
def settings_with_dataset(funding_dataset: Path) -> ApiSettings:
    return ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        funding_path=funding_dataset,
    )


@pytest.fixture
def app_with_funding_view(settings_with_dataset: ApiSettings) -> FastAPI:
    def _register(app: FastAPI, _container: AsyncContainer) -> None:
        app.include_router(funding_router)

    return create_app(
        settings_with_dataset,
        view_registrars=[_register],
        extra_providers=[FundingViewProvider()],
    )


@pytest.fixture
def funding_client(app_with_funding_view: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_with_funding_view) as c:
        yield c
