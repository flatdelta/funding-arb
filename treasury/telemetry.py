"""Cross-cutting tracing/metrics accessors for the treasury (hard review #6)."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator


_P = ParamSpec("_P")
_R = TypeVar("_R")

_PROPAGATOR = TraceContextTextMapPropagator()


def tracer() -> trace.Tracer:
    """The treasury tracer (no-op until a provider is installed)."""
    return trace.get_tracer("treasury")


def meter() -> metrics.Meter:
    """The treasury meter (no-op until a provider is installed)."""
    return metrics.get_meter("treasury")


def traced(span_name: str) -> Callable[[Callable[_P, Awaitable[_R]]], Callable[_P, Awaitable[_R]]]:
    """Wrap an async method in a span named ``span_name``."""

    def decorator(fn: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
        @functools.wraps(fn)
        async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with tracer().start_as_current_span(span_name):
                return await fn(*args, **kwargs)

        return wrapper

    return decorator


def current_traceparent() -> str | None:
    """W3C ``traceparent`` for the active span, or None when none is recording."""
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    return carrier.get("traceparent")


def context_from_traceparent(traceparent: str | None) -> Context | None:
    """Rebuild a parent :class:`Context` from a stored ``traceparent``."""
    if not traceparent:
        return None
    return _PROPAGATOR.extract({"traceparent": traceparent})


# -- metrics ------------------------------------------------------------------ #
# Created against the proxy meter at import: when init_telemetry installs the
# real MeterProvider the proxy instruments re-point to it, so emission before
# wiring is a no-op and after wiring exports. Recording helpers keep the
# attribute keys (edge, result, kind) consistent across the emitting modules.
_dispatch_total = meter().create_counter(
    "treasury.dispatch.total", description="Outbox rail dispatch attempts, by edge and result"
)
_dispatch_latency = meter().create_histogram(
    "treasury.dispatch.latency", unit="s", description="Rail dispatch call latency, by edge"
)
_rail_events_total = meter().create_counter(
    "treasury.rail_events.total", description="Persisted rail events, by kind (incl. frozen)"
)
_in_flight = meter().create_gauge(
    "treasury.transfers.in_flight", description="Transfers awaiting confirmation, sampled per poll"
)
_capital_idle = meter().create_gauge(
    "treasury.capital.idle", description="Reservable (idle, deployable) capital per venue+currency"
)
_capital_committed = meter().create_gauge(
    "treasury.capital.committed", description="Deployed capital (margin + reserved + in-flight) per venue+currency"
)


def record_dispatch(*, edge: str, accepted: bool, latency_s: float) -> None:
    """Count a rail dispatch attempt (by edge + result) and its call latency."""
    _dispatch_total.add(1, {"edge": edge, "result": "accepted" if accepted else "rejected"})
    _dispatch_latency.record(latency_s, {"edge": edge})


def record_rail_event(kind: str) -> None:
    _rail_events_total.add(1, {"kind": kind})


def record_in_flight(count: int) -> None:
    """Sample the current in-flight transfer count (0 included, so it resets)."""
    _in_flight.set(count)


def record_capital(*, venue: str, currency: str, idle: float, committed: float) -> None:
    """Sample a venue's idle vs deployed capital from a CapitalSnapshot."""
    attrs = {"venue": venue, "currency": currency}
    _capital_idle.set(idle, attrs)
    _capital_committed.set(committed, attrs)
