"""structlog for the guardian - the shared stdout config, service-tagged."""

from __future__ import annotations

from shared.logging import configure_stdout_logging


def configure_logging(debug: bool = False) -> None:
    configure_stdout_logging(
        service="guardian",
        debug=debug,
        noisy=("ccxt", "aiohttp", "asyncio", "urllib3", "sqlalchemy.engine"),
    )
