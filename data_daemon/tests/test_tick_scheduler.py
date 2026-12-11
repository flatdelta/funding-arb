"""Tests for the tick scheduler (debounce logic)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from data_daemon.application.tick_scheduler import TickScheduler


class TestFundingDebounce:
    def test_first_call_always_true(self) -> None:
        s = TickScheduler(funding_interval_min=15)
        assert s.should_collect_funding() is True

    def test_immediately_after_mark_is_false(self) -> None:
        s = TickScheduler(funding_interval_min=15)
        s.mark_funding_collected()
        assert s.should_collect_funding() is False

    def test_true_after_interval_elapsed(self) -> None:
        s = TickScheduler(funding_interval_min=15)
        # Simulate marking 16 minutes ago
        s._last_funding_time = datetime.now(UTC) - timedelta(minutes=16)
        assert s.should_collect_funding() is True

    def test_false_before_interval(self) -> None:
        s = TickScheduler(funding_interval_min=15)
        s._last_funding_time = datetime.now(UTC) - timedelta(minutes=10)
        assert s.should_collect_funding() is False


class TestPriceDebounce:
    def test_first_call_always_true(self) -> None:
        s = TickScheduler()
        assert s.should_collect_prices() is True

    def test_same_hour_is_false(self) -> None:
        s = TickScheduler()
        s.mark_prices_collected()
        assert s.should_collect_prices() is False

    def test_different_hour_is_true(self) -> None:
        s = TickScheduler()
        # Set last hour to a different hour
        s._last_price_hour = (datetime.now(UTC).hour + 1) % 24
        assert s.should_collect_prices() is True
