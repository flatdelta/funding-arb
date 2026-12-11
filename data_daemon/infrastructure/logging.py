"""structlog configuration for the data daemon - delegates to shared."""

from __future__ import annotations

from shared.logging import configure_stdout_logging


def configure_logging(debug: bool = False) -> None:
    configure_stdout_logging(
        service="data-daemon",
        debug=debug,
        noisy=("ccxt", "aiohttp", "asyncio", "urllib3"),
    )
