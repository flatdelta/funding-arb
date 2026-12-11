"""Tests for the RetryingSource decorator."""

from __future__ import annotations

from datetime import datetime

import pytest

from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.exchanges.retrying_source import (
    RetryingSource,
)
from data_daemon.tests import _TS, FakeFundingSource, make_funding_record


class _CountingSource(FakeFundingSource):
    """Source that fails N times, then succeeds."""

    def __init__(
        self,
        fail_times: int = 0,
        records: list[FundingRateRecord] | None = None,
    ) -> None:
        super().__init__("counting", records or [make_funding_record()])
        self._fail_times = fail_times
        self._attempt = 0

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        self._attempt += 1
        if self._attempt <= self._fail_times:
            raise ConnectionError(f"fail #{self._attempt}")
        return self.records


class TestRetrySuccess:
    """First call succeeds - no retries needed."""

    @pytest.mark.asyncio
    async def test_passes_through_result(self) -> None:
        inner = _CountingSource(fail_times=0)
        retrying = RetryingSource(inner, max_retries=3, base_delay=0.01)

        result = await retrying.fetch_funding_rates(_TS)

        assert len(result) == 1
        assert result[0].symbol == "BTCUSDT"
        assert inner._attempt == 1  # called exactly once


class TestRetryThenSuccess:
    """Transient failure followed by success on retry."""

    @pytest.mark.asyncio
    async def test_retries_on_transient_error(self) -> None:
        inner = _CountingSource(fail_times=2)
        retrying = RetryingSource(inner, max_retries=3, base_delay=0.01)

        result = await retrying.fetch_funding_rates(_TS)

        assert len(result) == 1
        # Failed twice, succeeded on 3rd attempt
        assert inner._attempt == 3

    @pytest.mark.asyncio
    async def test_single_retry_sufficient(self) -> None:
        inner = _CountingSource(fail_times=1)
        retrying = RetryingSource(inner, max_retries=3, base_delay=0.01)

        result = await retrying.fetch_funding_rates(_TS)

        assert len(result) == 1
        assert inner._attempt == 2


class TestRetryExhausted:
    """All retries fail - exception must propagate."""

    @pytest.mark.asyncio
    async def test_raises_after_max_retries(self) -> None:
        inner = _CountingSource(fail_times=99)  # always fails
        retrying = RetryingSource(inner, max_retries=3, base_delay=0.01)

        with pytest.raises(ConnectionError, match="fail #3"):
            await retrying.fetch_funding_rates(_TS)

        assert inner._attempt == 3  # tried exactly max_retries times

    @pytest.mark.asyncio
    async def test_single_retry_config(self) -> None:
        inner = _CountingSource(fail_times=99)
        retrying = RetryingSource(inner, max_retries=1, base_delay=0.01)

        with pytest.raises(ConnectionError, match="fail #1"):
            await retrying.fetch_funding_rates(_TS)

        assert inner._attempt == 1


class TestBackoffTiming:
    """Verify exponential delay between retries."""

    @pytest.mark.asyncio
    async def test_delays_increase_exponentially(self) -> None:
        from unittest.mock import AsyncMock, patch

        inner = _CountingSource(fail_times=3)
        base = 0.05
        retrying = RetryingSource(inner, max_retries=4, base_delay=base)

        mock_sleep = AsyncMock()
        with patch(
            "data_daemon.infrastructure.exchanges.retrying_source.asyncio.sleep",
            mock_sleep,
        ):
            await retrying.fetch_funding_rates(_TS)

        # 3 failures -> 3 sleeps: base*1, base*2, base*4
        delays = [call.args[0] for call in mock_sleep.call_args_list]
        assert len(delays) == 3
        assert delays[0] == pytest.approx(base * 1)
        assert delays[1] == pytest.approx(base * 2)
        assert delays[2] == pytest.approx(base * 4)


class TestDelegation:
    """Verify exchange_name and lifecycle delegate to inner source."""

    @pytest.mark.asyncio
    async def test_exchange_name_delegates(self) -> None:
        inner = _CountingSource()
        retrying = RetryingSource(inner)
        assert retrying.exchange_name == "counting"

    @pytest.mark.asyncio
    async def test_connect_close_delegate(self) -> None:
        """Verify lifecycle methods are forwarded to inner source."""
        inner = _CountingSource(fail_times=0)
        # Add connect/close to our counting source for this test
        connected = False
        closed = False

        async def _connect() -> None:
            nonlocal connected
            connected = True

        async def _close() -> None:
            nonlocal closed
            closed = True

        inner.connect = _connect  # type: ignore[attr-defined]
        inner.close = _close  # type: ignore[attr-defined]

        retrying = RetryingSource(inner)
        await retrying.connect()
        assert connected

        await retrying.close()
        assert closed
