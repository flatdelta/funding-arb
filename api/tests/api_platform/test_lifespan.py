"""Lifespan hook orchestration in ``create_app``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.tests.conftest import TEST_TOKEN


def _make_app(register: Callable[[FastAPI, object], None]) -> FastAPI:
    settings = ApiSettings(bearer_token=SecretStr(TEST_TOKEN))
    return create_app(settings, view_registrars=[register])


def test_startup_hook_runs_and_shutdown_runs_in_lifo_order() -> None:
    events: list[str] = []

    def _register(app: FastAPI, _container: object) -> None:
        async def _hook_a() -> Callable[[], Awaitable[None]]:
            events.append("start_a")

            async def _stop() -> None:
                events.append("stop_a")

            return _stop

        async def _hook_b() -> Callable[[], Awaitable[None]]:
            events.append("start_b")

            async def _stop() -> None:
                events.append("stop_b")

            return _stop

        app.state.startup_hooks = [_hook_a, _hook_b]

    app = _make_app(_register)

    with TestClient(app):
        # startup ran in declaration order
        assert events == ["start_a", "start_b"]

    # shutdown ran in LIFO order
    assert events == ["start_a", "start_b", "stop_b", "stop_a"]


def test_startup_hook_returning_none_skips_shutdown() -> None:
    """A hook that returns ``None`` (no cleanup needed) must not be added to the shutdown stack -
    otherwise lifespan would try to call ``None``.
    """
    events: list[str] = []

    def _register(app: FastAPI, _container: object) -> None:
        async def _hook() -> None:
            events.append("start")
            return None

        app.state.startup_hooks = [_hook]

    app = _make_app(_register)
    with TestClient(app):
        pass
    assert events == ["start"]


def test_no_startup_hooks_is_a_noop() -> None:
    """Apps without any registered hooks must boot/teardown normally."""
    app = _make_app(lambda _app, _c: None)
    with TestClient(app) as client:
        # Sanity: app responds to /alive even with no hooks registered.
        resp = client.get("/api/v1/_alive")
        assert resp.status_code == 200


@pytest.mark.parametrize("with_cors", [True, False])
def test_lifespan_does_not_break_existing_middleware(with_cors: bool) -> None:
    """Smoke test: lifespan + CORS toggle don't interfere with each other."""
    settings = ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        cors_origins="https://x.example.com" if with_cors else "",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/api/v1/_alive")
        assert resp.status_code == 200
