"""structlog configuration for the treasury services - delegates to shared."""

from __future__ import annotations

from shared.logging import configure_stdout_logging


def configure_logging(debug: bool = False) -> None:
    configure_stdout_logging(
        service="treasury",
        debug=debug,
        noisy=("ccxt", "aiohttp", "asyncio", "urllib3", "sqlalchemy.engine"),
    )
