"""close_reason canonical enum - endpoint + contract test against ExitReason."""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.trading_view.presentation.dtos import CLOSE_REASONS


def test_close_reasons_match_bot_exit_reason() -> None:
    """If ``ExitReason`` grows a new value, this test fails - bump CLOSE_REASONS."""
    from bot.domain.entities.position_types import ExitReason

    closeable = {r.value for r in ExitReason} - {"entry_signal"}
    assert closeable == CLOSE_REASONS, (
        f"close_reason enum drift: api={sorted(CLOSE_REASONS)} vs bot ExitReason (close-only)={sorted(closeable)}"
    )


def test_close_reasons_endpoint_returns_canonical_list(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/live/trades/close-reasons", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert sorted(body["reasons"]) == sorted(CLOSE_REASONS)


def test_close_reasons_endpoint_404_for_unconfigured_mode(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/dry_run/trades/close-reasons", headers=auth_headers)
    assert resp.status_code == 404
