"""treasury.telemetry - tracer/meter/traced are no-op-safe without a collector."""

from __future__ import annotations

import pytest
from opentelemetry import context as otel_context
from opentelemetry import trace

from shared.logging import add_trace_context
from treasury.telemetry import (
    context_from_traceparent,
    current_traceparent,
    meter,
    record_capital,
    record_dispatch,
    record_in_flight,
    record_rail_event,
    traced,
    tracer,
)


def test_tracer_span_is_noop_safe_without_collector() -> None:
    with tracer().start_as_current_span("noop-span") as span:
        span.set_attribute("transfer_id", "t-1")


def test_meter_instruments_are_noop_safe_without_collector() -> None:
    meter().create_counter("treasury_test_noop").add(1)
    meter().create_up_down_counter("treasury_test_gauge").add(3)


async def test_traced_decorator_preserves_result() -> None:
    calls = {"n": 0}

    @traced("treasury.test_op")
    async def op(x: int) -> int:
        calls["n"] += 1
        return x * 2

    assert await op(21) == 42
    assert calls["n"] == 1


async def test_traced_decorator_propagates_exceptions() -> None:
    @traced("treasury.test_boom")
    async def boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await boom()


def test_current_traceparent_is_none_without_active_span() -> None:
    # No SDK provider installed in tests -> no recording span -> no header.
    assert current_traceparent() is None


def test_context_from_traceparent_none_returns_none() -> None:
    assert context_from_traceparent(None) is None
    assert context_from_traceparent("") is None


def test_context_from_traceparent_parses_w3c_header() -> None:
    # Round-trips a real W3C traceparent into a parent context carrying the
    # producer's trace_id - the cross-process link the outbox hop relies on.
    header = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    ctx = context_from_traceparent(header)
    assert ctx is not None
    span_ctx = trace.get_current_span(ctx).get_span_context()
    assert span_ctx.trace_id == 0x0AF7651916CD43DD8448EB211C80319C
    assert span_ctx.span_id == 0xB7AD6B7169203331


def test_add_trace_context_noop_without_active_span() -> None:
    # No recording span -> invalid span context -> log line unchanged.
    assert add_trace_context(None, "info", {"event": "x"}) == {"event": "x"}


def test_add_trace_context_tags_active_trace() -> None:
    ctx = context_from_traceparent("00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01")
    assert ctx is not None
    token = otel_context.attach(ctx)
    try:
        out = add_trace_context(None, "info", {"event": "x"})
    finally:
        otel_context.detach(token)
    assert out["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
    assert out["span_id"] == "b7ad6b7169203331"


def test_metric_recorders_are_noop_safe_without_collector() -> None:
    # Both result branches of record_dispatch + the event/in-flight recorders
    # must be harmless with no MeterProvider installed (proxy instruments).
    record_dispatch(edge="binance->okx", accepted=True, latency_s=0.012)
    record_dispatch(edge="binance->okx", accepted=False, latency_s=0.5)
    record_rail_event("confirmed")
    record_rail_event("frozen")
    record_in_flight(0)
    record_in_flight(3)
    record_capital(venue="binance", currency="USDT", idle=1200.0, committed=800.0)
