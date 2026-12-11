"""Fixtures for system_view tests - synthetic heartbeat / config / gate-state files."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import orjson
import pytest
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.presentation.router import funding_router
from api.system_view.application.di import SystemViewProvider
from api.system_view.infrastructure.path_registry import (
    BotConfigPathRegistry,
    BotGateStatePathRegistry,
    BotHeartbeatPathRegistry,
)
from api.system_view.presentation.router import system_bot_router, system_global_router
from api.tests.conftest import TEST_TOKEN
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


# Tests in this module use ``LIVE`` as the canonical mode for endpoint paths
# and registry seeding.
TEST_MODE = "live"


@pytest.fixture
def runtime_dir(tmp_path: Path) -> Path:
    """Layout that mirrors how the daemon writes artefacts (data_ccxt/...)."""
    market = tmp_path / "market"
    market.mkdir(parents=True)
    return tmp_path


@pytest.fixture
def heartbeat_path(runtime_dir: Path) -> Path:
    path = runtime_dir / "daemon_heartbeat.json"
    payload = {
        "ts": datetime.now(UTC).isoformat(),
        "tick": 42,
        "cex": ["binance", "okx"],
        "dex": ["aster", "lighter", "hyperliquid"],
        "errors_last_hour": {
            "binance": {"rate_limit": 2, "timeout": 1},
        },
    }
    path.write_bytes(orjson.dumps(payload))
    return path


@pytest.fixture
def funding_dataset(runtime_dir: Path) -> Path:
    """Fresh parquet dataset via daemon writer so freshness reports it as ok."""
    writer = ParquetMarketDataWriter(str(runtime_dir / "market"))
    writer.initialize()
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="binance",
                rate=0.0001,
                rate_8h=0.0001,
                interval_hours=8,
            )
        ]
    )
    return runtime_dir / "market" / FUNDING_RATES_DIRNAME


@pytest.fixture
def config_path(runtime_dir: Path) -> Path:
    path = runtime_dir / "config.live.json"
    payload = {
        "position_size_usd": 250,
        "leverage": 1,
        "max_positions": 4,
        "min_avg_spread_3d_apr": 103,
        "max_avg_spread_3d_apr": 200,
        # Secret-shaped keys - must be filtered out of the response by the
        # whitelist.
        "binance_api_key": "must-not-leak",  # pragma: allowlist secret
        "binance_api_secret": "also-must-not-leak",  # pragma: allowlist secret
    }
    path.write_bytes(orjson.dumps(payload))
    return path


@pytest.fixture
def gate_state_path(runtime_dir: Path) -> Path:
    path = runtime_dir / "bot_gate_state.json"
    payload = {
        "kill_switch": {"active": False, "since": None, "reason": None},
        "halt_switch": {"halted": False, "since": None, "reason": None},
        "pre_liq": {
            "threshold": 0.4,
            "last_check_at": datetime.now(UTC).isoformat(),
            "current_max_margin_ratio": 0.32,
        },
    }
    path.write_bytes(orjson.dumps(payload))
    return path


@pytest.fixture
def bot_heartbeat_path(runtime_dir: Path) -> Path:
    path = runtime_dir / "bot_heartbeat_live.json"
    payload = {
        "ts": datetime.now(UTC).isoformat(),
        "state": "running",
        "loop_tick": 998877,
        "uptime_seconds": 84213,
        "version": "1.4.2",
        "phase_timeouts": 2,
        "last_phase_timeout_ts": datetime.now(UTC).isoformat(),
        "last_phase_timeout_phase": "scan",
    }
    path.write_bytes(orjson.dumps(payload))
    return path


@pytest.fixture
def settings_with_artefacts(
    funding_dataset: Path,
    heartbeat_path: Path,
    config_path: Path,
    gate_state_path: Path,
    bot_heartbeat_path: Path,
    runtime_dir: Path,
) -> ApiSettings:
    # Only the "live" bot is wired for system_view tests via tmp config_api.json.
    bots_config = runtime_dir / "config_api.json"
    bots_config.write_bytes(
        orjson.dumps(
            {
                "bots": {
                    TEST_MODE: {
                        "state_db_url": "postgresql+psycopg://stub:stub@localhost:5432/stub",  # pragma: allowlist secret
                        "config_path": str(config_path),
                        "gate_state_path": str(gate_state_path),
                        "bot_heartbeat_path": str(bot_heartbeat_path),
                    }
                }
            }
        )
    )
    return ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        funding_path=funding_dataset,
        liquidity_path=runtime_dir / "market" / "liquidity",
        prices_path=runtime_dir / "market" / "prices_hourly",
        heartbeat_path=heartbeat_path,
        bots_config_path=bots_config,
    )


@pytest.fixture
def app_with_system_view(settings_with_artefacts: ApiSettings) -> FastAPI:
    def _funding(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(funding_router)

    def _system(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    return create_app(
        settings_with_artefacts,
        view_registrars=[_funding, _system],
        extra_providers=[FundingViewProvider(), SystemViewProvider()],
    )


@pytest.fixture
def system_client(app_with_system_view: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_with_system_view) as c:
        yield c


def make_settings_with_single_bot(
    tmp_path: Path,
    *,
    config_path: Path | None = None,
    gate_state_path: Path | None = None,
) -> ApiSettings:
    """Helper for tests that need an ApiSettings wired with one ``live`` bot via a tmp
    ``config_api.json``.
    """
    bots_config = tmp_path / "config_api.json"
    bots_config.write_bytes(
        orjson.dumps(
            {
                "bots": {
                    TEST_MODE: {
                        "state_db_url": "postgresql+psycopg://stub:stub@localhost:5432/stub",  # pragma: allowlist secret
                        "config_path": str(config_path or (tmp_path / "no-config.json")),
                        "gate_state_path": str(gate_state_path or (tmp_path / "no-gates.json")),
                    }
                }
            }
        )
    )
    return ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        bots_config_path=bots_config,
    )


# Unit-level helpers (build a single-mode registry around a path)


def make_config_registry(path: Path) -> BotConfigPathRegistry:
    return BotConfigPathRegistry({TEST_MODE: path})


def make_gate_state_registry(path: Path) -> BotGateStatePathRegistry:
    return BotGateStatePathRegistry({TEST_MODE: path})


def make_bot_heartbeat_registry(path: Path) -> BotHeartbeatPathRegistry:
    return BotHeartbeatPathRegistry({TEST_MODE: path})
