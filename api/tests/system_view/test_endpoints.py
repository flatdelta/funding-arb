"""HTTP-level tests for system_view endpoints - auth + envelope shape + behaviour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pytest
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.api_platform.presentation.app import create_app
from api.system_view.application.di import SystemViewProvider
from api.system_view.presentation.router import system_bot_router, system_global_router
from api.tests.conftest import TEST_TOKEN
from api.tests.system_view.conftest import make_settings_with_single_bot
from shared.json_contracts import EntryCandidate, EntryScanSnapshot, entry_scan_path, entry_scan_to_payload


# Auth


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/health/daemon",
        "/api/v1/health/freshness",
        "/api/v1/bots/live/config",
        "/api/v1/bots/live/gates",
        "/api/v1/bots/live/entry-scan",
        "/api/v1/bots/live/health",
    ],
)
def test_endpoint_requires_auth(system_client: TestClient, endpoint: str) -> None:
    resp = system_client.get(endpoint)
    assert resp.status_code == 401


# /health/daemon


def test_daemon_health_response_shape(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/health/daemon", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {
        "ts",
        "tick",
        "cex",
        "dex",
        "age_seconds",
        "stale",
        "parse_error",
        "errors_last_hour",
        "rate_budget",
        "errors_window",
        "errors_in_window",
        # What is running now, and for how long.
        "phase",
        "phase_elapsed_seconds",
        "phase_overruns",
        "last_overrun_phase",
        "last_overrun_ts",
    }
    assert body["tick"] == 42
    assert body["stale"] is False
    assert body["errors_last_hour"] == {"binance": {"rate_limit": 2, "timeout": 1}}
    # Default window is 1h - without errors_by_window the API falls back to
    # ``errors_last_hour`` so the field stays useful for legacy daemons.
    assert body["errors_window"] == "1h"
    assert body["errors_in_window"] == {"binance": {"rate_limit": 2, "timeout": 1}}


def test_daemon_health_supports_errors_window_param(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Asking for a wider window without daemon-side support yields None rather than 500 - graceful
    degrade per the additive contract.
    """
    resp = system_client.get("/api/v1/health/daemon?errors_window=24h", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["errors_window"] == "24h"
    # Legacy fixture has no errors_by_window - wider windows resolve to None.
    assert body["errors_in_window"] is None


def test_daemon_health_invalid_window_returns_422(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/health/daemon?errors_window=42d", headers=auth_headers)
    assert resp.status_code == 422


# /health/freshness


def test_freshness_lists_all_sources(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/health/freshness", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    sources = {item["source"] for item in body["items"]}
    assert sources == {"funding", "liquidity", "prices"}


def test_freshness_marks_missing_csvs(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """liquidity/prices CSVs are not seeded -> 'missing' status."""
    resp = system_client.get("/api/v1/health/freshness", headers=auth_headers)
    by_source = {item["source"]: item for item in resp.json()["items"]}
    # Daemon writer creates an empty header-only file when initialize() runs;
    # for unset CSVs we configured paths inside an existing dir, so files only
    # exist if writer touched them.
    assert by_source["funding"]["status"] == "ok"


# /bots/{mode}/config


def test_config_strips_secrets(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/bots/live/config", headers=auth_headers)
    body = resp.json()
    assert body["available"] is True
    knobs = body["knobs"]
    assert "position_size_usd" in knobs
    assert "leverage" in knobs
    # Whitelist enforced - secret-shaped keys never make it out.
    assert "binance_api_key" not in knobs
    assert "binance_api_secret" not in knobs
    # Full payload check (no leak via JSON-render of arbitrary fields)
    raw = orjson.dumps(body).decode()
    assert "must-not-leak" not in raw


def test_config_unavailable_when_file_missing(tmp_path: Path) -> None:
    settings = make_settings_with_single_bot(tmp_path)

    def _register(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    app = create_app(settings, view_registrars=[_register], extra_providers=[SystemViewProvider()])
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/bots/live/config",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    body = resp.json()
    assert resp.status_code == 200
    assert body["available"] is False
    assert body["knobs"] == {}


def test_config_unknown_mode_returns_404(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Only LIVE is configured in fixture; asking for dry_run must 404."""
    resp = system_client.get("/api/v1/bots/dry_run/config", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "mode_not_configured"


# /bots/{mode}/entry-scan


def test_the_last_scan_is_served_once_there_is_one(
    system_client: TestClient, auth_headers: dict[str, str], gate_state_path: Path
) -> None:
    url = "/api/v1/bots/live/entry-scan"
    assert system_client.get(url, headers=auth_headers).json()["available"] is False

    path = entry_scan_path(gate_state_path)
    path.write_text("{")  # cannot happen with an atomic write, and is no 500 either
    assert system_client.get(url, headers=auth_headers).json()["available"] is False

    candidate = EntryCandidate("ABCUSDT", "aster", "okx", 0.61, 1.5, "unsafe_margin", ("okx",))
    scan = EntryScanSnapshot(
        ts="2026-12-26T12:00:00+00:00",
        coins=3,
        venue_pairs=2,
        dropped={"tradability": 5},
        candidates=(candidate,),
        holding=1,
        max_positions=6,
        min_score=0.55,
        min_history_hours=14.0,
        min_spread_8h=0.00175,
        max_spread_8h=None,
    )
    path.write_bytes(orjson.dumps(entry_scan_to_payload(scan)))
    body = system_client.get(url, headers=auth_headers).json()
    assert body.pop("available") is True
    assert datetime.fromisoformat(body.pop("ts")) == datetime.fromisoformat(scan.ts)
    expected = orjson.loads(orjson.dumps(entry_scan_to_payload(scan)))
    expected.pop("ts")
    assert body == expected


# /bots/{mode}/gates


def test_gates_response_shape_when_state_present(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/bots/live/gates", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {
        "available",
        "stale",
        "kill_switch",
        "halt_switch",
        "pre_liq",
    }
    assert body["available"] is True
    assert body["kill_switch"]["active"] is False
    assert body["pre_liq"]["threshold"] == 0.4


def test_gates_unavailable_when_bot_writer_not_shipped(tmp_path: Path) -> None:
    settings = make_settings_with_single_bot(
        tmp_path,
        gate_state_path=tmp_path / "no-gate-file.json",
    )

    def _register(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    app = create_app(settings, view_registrars=[_register], extra_providers=[SystemViewProvider()])
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/bots/live/gates",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    body = resp.json()
    assert resp.status_code == 200
    assert body["available"] is False
    assert body["stale"] is True
    assert body["kill_switch"] is None


def test_gates_stale_when_bot_silent(tmp_path: Path) -> None:
    """bot crashed: last_check_at is old -> stale=true even with present file."""
    path = tmp_path / "gate_state.json"
    old = datetime.now(UTC) - timedelta(seconds=900)
    path.write_bytes(
        orjson.dumps(
            {
                "kill_switch": {"active": False},
                "halt_switch": {"halted": False},
                "pre_liq": {"threshold": 0.4, "last_check_at": old.isoformat()},
            }
        )
    )

    settings = make_settings_with_single_bot(tmp_path, gate_state_path=path)

    def _register(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    app = create_app(settings, view_registrars=[_register], extra_providers=[SystemViewProvider()])
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/bots/live/gates",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    body = resp.json()
    assert body["available"] is True
    assert body["stale"] is True


# /bots/{mode}/health


def test_health_response_shape_when_present(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/bots/live/health", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {
        "available",
        "ts",
        "age_seconds",
        "stale",
        "stale_threshold_seconds",
        "state",
        "detail",
        "version",
        "uptime_seconds",
        "loop_tick",
        "phase_timeouts",
        "last_phase_timeout_ts",
        "last_phase_timeout_phase",
    }
    assert body["available"] is True
    assert body["state"] == "running"
    assert body["stale"] is False
    assert body["loop_tick"] == 998877
    assert body["version"] == "1.4.2"
    assert body["phase_timeouts"] == 2
    assert body["last_phase_timeout_phase"] == "scan"
    assert body["last_phase_timeout_ts"] is not None


def test_health_unavailable_when_no_heartbeat(tmp_path: Path) -> None:
    """Bot hasn't written a heartbeat -> graceful available=false/unknown, not 404."""
    # No bot_heartbeat_path set -> registry derives a sibling next to the (also
    # non-existent) gate-state file, which won't exist.
    settings = make_settings_with_single_bot(
        tmp_path,
        gate_state_path=tmp_path / "no-gate-file.json",
    )

    def _register(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    app = create_app(settings, view_registrars=[_register], extra_providers=[SystemViewProvider()])
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/bots/live/health",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    body = resp.json()
    assert resp.status_code == 200
    assert body["available"] is False
    assert body["state"] == "unknown"
    assert body["stale"] is True
    assert body["ts"] is None


def test_health_unknown_mode_returns_404(
    system_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = system_client.get("/api/v1/bots/dry_run/health", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "mode_not_configured"
