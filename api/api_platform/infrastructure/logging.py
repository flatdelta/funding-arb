"""Structured logging for the API process - delegates to shared."""

from __future__ import annotations

from shared.logging import setup_logging as _shared_setup_logging


def setup_logging(level: str = "INFO", log_dir: str = "logs") -> None:
    _shared_setup_logging(
        level,
        log_dir,
        service="funding-api",
        log_filename="api.log",
        noisy=("uvicorn.access", "uvicorn.error", "asyncio"),
    )
