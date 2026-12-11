"""Structured logging via structlog."""

import logging
import os
import sys
from collections.abc import MutableMapping
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import orjson
import structlog
from opentelemetry import trace
from structlog.typing import Processor


def add_trace_context(_logger: object, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """structlog processor: tag each log line with the active trace/span id."""
    span_ctx = trace.get_current_span().get_span_context()
    if span_ctx.is_valid:
        event_dict["trace_id"] = format(span_ctx.trace_id, "032x")
        event_dict["span_id"] = format(span_ctx.span_id, "016x")
    return event_dict


def configure_stdout_logging(*, service: str, debug: bool = False, noisy: tuple[str, ...] = ()) -> None:
    """structlog -> stdout: coloured for a human, JSON for a collector."""
    level = logging.DEBUG if debug else logging.INFO
    for name in noisy:
        logging.getLogger(name).setLevel(logging.WARNING)

    fmt = os.getenv("LOG_FORMAT", "").lower()
    use_json = fmt == "json" or (fmt != "console" and not sys.stdout.isatty())
    renderer: Processor = (
        structlog.processors.JSONRenderer(serializer=orjson_serializer)
        if use_json
        else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            add_trace_context,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )
    structlog.contextvars.bind_contextvars(service=service)


def orjson_serializer(obj: Any, default: Any = None, **_kwargs: Any) -> str:
    """Adapter so structlog's ``JSONRenderer`` can use orjson."""
    return orjson.dumps(obj, default=default).decode()


def setup_logging(
    level: str = "INFO",
    log_dir: str = "logs",
    *,
    service: str = "bot",
    log_filename: str = "bot.log",
    noisy: tuple[str, ...] = ("websockets", "urllib3", "aiohttp", "ccxt", "lighter"),
) -> None:
    """The shared file-family config (console + RotatingFileHandler via the stdlib bridge) for bot /
    backtester / api. Parameterised by ``service`` + ``log_filename`` + ``noisy`` so the api no
    longer keeps a near-duplicate.
    """
    log_level = logging.getLevelName(level.upper())

    Path(log_dir).mkdir(parents=True, exist_ok=True)
    log_file = str(Path(log_dir) / log_filename)

    # Shared pre-chain (runs inside structlog before stdlib)
    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        add_trace_context,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ]

    # Console: pretty in terminal, JSON in Docker
    if sys.stderr.isatty():
        console_formatter = structlog.stdlib.ProcessorFormatter(
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.TimeStamper(fmt="%H:%M:%S.%f", utc=False),
                structlog.dev.ConsoleRenderer(colors=True, pad_level=True),
            ],
        )
    else:
        console_formatter = structlog.stdlib.ProcessorFormatter(
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.TimeStamper(fmt="iso", utc=True),
                structlog.processors.dict_tracebacks,
                structlog.processors.JSONRenderer(serializer=orjson_serializer),
            ],
        )

    # File: always JSON with structured tracebacks
    file_formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(serializer=orjson_serializer),
        ],
    )

    # Handlers
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(console_formatter)

    file_handler = RotatingFileHandler(
        filename=log_file,
        maxBytes=50 * 1024 * 1024,  # 50 MB
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(file_formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(console_handler)
    root.addHandler(file_handler)
    root.setLevel(log_level)

    # Configure structlog -> stdlib
    structlog.configure(
        processors=shared_processors,
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Silence noisy libs
    for name in noisy:
        logging.getLogger(name).setLevel(logging.WARNING)

    structlog.contextvars.bind_contextvars(service=service)
    structlog.get_logger().info("logging_initialized", file=log_file, level=level)
