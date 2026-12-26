"""Funding-arb dashboard API - uvicorn entry point."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import uvicorn
from dishka import AsyncContainer
from fastapi import FastAPI

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.logging import setup_logging
from api.api_platform.presentation.app import create_app
from api.capital_view.application.di import CapitalViewProvider
from api.capital_view.presentation.router import capital_router
from api.funding_view.application.di import FundingViewProvider
from api.funding_view.infrastructure.snapshot_prewarmer import SnapshotPrewarmer
from api.funding_view.presentation.router import funding_router, spreads_router
from api.system_view.application.di import SystemViewProvider
from api.system_view.presentation.router import system_bot_router, system_global_router
from api.trading_view.application.di import TradingViewProvider
from api.trading_view.presentation.router import trading_router
from api.treasury_view.application.di import TreasuryViewProvider
from api.treasury_view.presentation.router import treasury_router


def _register_funding_view(app: FastAPI, container: AsyncContainer) -> None:
    app.include_router(funding_router)
    app.include_router(spreads_router)

    async def _start_prewarmer() -> Callable[[], Awaitable[None]]:
        prewarmer = await container.get(SnapshotPrewarmer)
        await prewarmer.start()
        return prewarmer.stop

    hooks = list(getattr(app.state, "startup_hooks", ()))
    hooks.append(_start_prewarmer)
    app.state.startup_hooks = hooks


def _register_system_view(app: FastAPI, _container: AsyncContainer) -> None:
    app.include_router(system_global_router)
    app.include_router(system_bot_router)


def _register_trading_view(app: FastAPI, _container: AsyncContainer) -> None:
    app.include_router(trading_router)


def _register_treasury_view(app: FastAPI, _container: AsyncContainer) -> None:
    app.include_router(treasury_router)


def _register_capital_view(app: FastAPI, _container: AsyncContainer) -> None:
    app.include_router(capital_router)


def main() -> None:
    # pydantic-settings populates fields from env (FUNDING_API_*) at runtime;
    # mypy can't see that, so we silence the missing-arg complaint here.
    settings = ApiSettings()  # type: ignore[call-arg]
    setup_logging(level=settings.log_level)
    app = create_app(
        settings,
        view_registrars=[
            _register_funding_view,
            _register_system_view,
            _register_trading_view,
            _register_treasury_view,
            _register_capital_view,
        ],
        extra_providers=[
            FundingViewProvider(),
            SystemViewProvider(),
            TradingViewProvider(),
            TreasuryViewProvider(),
            CapitalViewProvider(),
        ],
    )
    # Single worker is sufficient for the dashboard's expected load (<= 5 concurrent consumers
    # per the design doc). When sustained RPS rises past ~20 or CPU-bound handlers appear,
    # switch to gunicorn -k uvicorn.workers.UvicornWorker against an import-string + factory
    # wrapper.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        loop="uvloop",
        http="httptools",
        log_config=None,
    )


if __name__ == "__main__":
    main()
