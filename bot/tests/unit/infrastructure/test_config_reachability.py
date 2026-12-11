"""Tests for the reachability pre-flight."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.balance import Balance
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.config.reachability import check_reachability, probe_venue


class _StubGateway:
    """Only `fetch_balance` is exercised; the rest of the port is unused."""

    def __init__(self, *, balance: Balance | None = None, error: Exception | None = None, delay: float = 0.0) -> None:
        self._balance = balance
        self._error = error
        self._delay = delay
        self.calls = 0

    async def fetch_balance(self) -> Balance:
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        assert self._balance is not None
        return self._balance


def _balance(exchange: str, equity: str, free: str) -> Balance:
    return Balance(
        exchange=Exchange(exchange),
        total_equity=Money(Decimal(equity)),
        used_margin=Money(Decimal(equity) - Decimal(free)),
        free_margin=Money(Decimal(free)),
        timestamp=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_reachable_venue_reports_equity() -> None:
    gw = _StubGateway(balance=_balance("binance", "231.75", "200.00"))

    result = await probe_venue(Exchange("binance"), gw)  # type: ignore[arg-type]

    assert result.ok
    assert result.error is None
    assert "231.75" in result.detail
    assert "200.00" in result.detail


@pytest.mark.asyncio
async def test_failure_is_reported_not_raised() -> None:
    gw = _StubGateway(error=RuntimeError("407, message='Proxy Authentication Required'"))

    result = await probe_venue(Exchange("binance"), gw)  # type: ignore[arg-type]

    assert not result.ok
    assert result.error is not None
    assert "RuntimeError" in result.error
    assert "Proxy Authentication Required" in result.error


@pytest.mark.asyncio
async def test_error_text_is_collapsed_to_one_line() -> None:
    gw = _StubGateway(error=RuntimeError("binance GET\n   https://fapi.binance.com/x\n   body"))

    result = await probe_venue(Exchange("binance"), gw)  # type: ignore[arg-type]

    assert result.error is not None
    assert "\n" not in result.error


@pytest.mark.asyncio
async def test_long_error_text_is_truncated() -> None:
    gw = _StubGateway(error=RuntimeError("x" * 5000))

    result = await probe_venue(Exchange("okx"), gw)  # type: ignore[arg-type]

    assert result.error is not None
    assert len(result.error) < 300


@pytest.mark.asyncio
async def test_hung_venue_times_out_instead_of_hanging_the_preflight() -> None:
    gw = _StubGateway(balance=_balance("kucoin", "10", "10"), delay=5.0)

    result = await probe_venue(Exchange("kucoin"), gw, timeout_sec=0.01)  # type: ignore[arg-type]

    assert not result.ok
    assert result.error is not None
    assert "timeout" in result.error


@pytest.mark.asyncio
async def test_one_dead_venue_does_not_hide_the_healthy_ones() -> None:
    gateways = {
        Exchange("binance"): _StubGateway(error=RuntimeError("407")),
        Exchange("okx"): _StubGateway(balance=_balance("okx", "500", "500")),
        Exchange("bybit"): _StubGateway(balance=_balance("bybit", "100", "100")),
    }

    results = await check_reachability(gateways)  # type: ignore[arg-type]

    assert len(results) == 3
    by_venue = {r.venue: r for r in results}
    assert not by_venue["binance"].ok
    assert by_venue["okx"].ok
    assert by_venue["bybit"].ok
    # Every gateway was asked exactly once - the probe does not retry on its
    # own; RetryingGateway already owns that policy.
    assert all(gw.calls == 1 for gw in gateways.values())


@pytest.mark.asyncio
async def test_empty_registry_is_vacuously_reachable() -> None:
    assert await check_reachability({}) == []
