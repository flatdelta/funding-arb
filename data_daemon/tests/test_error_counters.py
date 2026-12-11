"""ErrorCounters - rolling-window unit tests + exception categorisation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from data_daemon.application.error_counters import ErrorCounters, categorize_exception
from data_daemon.domain.error_categories import ErrorCategory


_ANCHOR = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)


def test_unknown_source_is_silently_ignored() -> None:
    counters = ErrorCounters(["binance"])
    counters.bump("never-heard-of", ErrorCategory.RATE_LIMIT, now=_ANCHOR)
    snap = counters.snapshot(now=_ANCHOR)
    # Unknown source not surfaced; known source has all zeros.
    assert "never-heard-of" not in snap
    assert snap["binance"] == {"rate_limit": 0, "timeout": 0, "validation": 0, "generic": 0}


def test_initial_snapshot_is_all_zeros() -> None:
    counters = ErrorCounters(["binance", "okx"])
    snap = counters.snapshot(now=_ANCHOR)
    assert set(snap) == {"binance", "okx"}
    for buckets in snap.values():
        assert buckets == {"rate_limit": 0, "timeout": 0, "validation": 0, "generic": 0}


def test_bumps_within_same_minute_accumulate() -> None:
    counters = ErrorCounters(["binance"])
    for _ in range(5):
        counters.bump("binance", ErrorCategory.RATE_LIMIT, now=_ANCHOR)
    snap = counters.snapshot(now=_ANCHOR)
    assert snap["binance"]["rate_limit"] == 5


def test_old_bumps_roll_off_after_60_minutes() -> None:
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.TIMEOUT, now=_ANCHOR)
    assert counters.snapshot(now=_ANCHOR)["binance"]["timeout"] == 1
    # Within window -> still 1
    assert counters.snapshot(now=_ANCHOR + timedelta(minutes=30))["binance"]["timeout"] == 1
    # Just past window - slot has rolled out
    later = _ANCHOR + timedelta(minutes=61)
    assert counters.snapshot(now=later)["binance"]["timeout"] == 0


def test_bumps_across_different_minutes_all_visible_within_window() -> None:
    counters = ErrorCounters(["binance"])
    for i in range(10):
        counters.bump("binance", ErrorCategory.GENERIC, now=_ANCHOR + timedelta(minutes=i))
    snap = counters.snapshot(now=_ANCHOR + timedelta(minutes=10))
    assert snap["binance"]["generic"] == 10


def test_categories_are_independent_per_source() -> None:
    counters = ErrorCounters(["binance", "okx"])
    counters.bump("binance", ErrorCategory.RATE_LIMIT, now=_ANCHOR)
    counters.bump("okx", ErrorCategory.TIMEOUT, now=_ANCHOR)
    snap = counters.snapshot(now=_ANCHOR)
    assert snap["binance"]["rate_limit"] == 1
    assert snap["binance"]["timeout"] == 0
    assert snap["okx"]["timeout"] == 1
    assert snap["okx"]["rate_limit"] == 0


def test_huge_clock_jump_clears_window() -> None:
    """If the daemon was paused for >60 min, the next snapshot must be all zeros."""
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.TIMEOUT, now=_ANCHOR)
    much_later = _ANCHOR + timedelta(hours=12)
    snap = counters.snapshot(now=much_later)
    assert snap["binance"]["timeout"] == 0


def test_snapshot_does_not_advance_on_backwards_clock() -> None:
    """A backward-stepping clock must not blow up; current minute stays put."""
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.GENERIC, now=_ANCHOR)
    earlier = _ANCHOR - timedelta(minutes=5)
    # Should not raise; counter is preserved.
    snap = counters.snapshot(now=earlier)
    assert snap["binance"]["generic"] == 1


# categorize_exception


def test_timeout_recognised() -> None:
    # asyncio.TimeoutError is now an alias for TimeoutError on 3.14.
    assert categorize_exception(TimeoutError()) == ErrorCategory.TIMEOUT


def test_validation_recognised() -> None:
    assert categorize_exception(ValueError("bad")) == ErrorCategory.VALIDATION
    assert categorize_exception(KeyError("missing")) == ErrorCategory.VALIDATION
    assert categorize_exception(TypeError("nope")) == ErrorCategory.VALIDATION


def test_generic_for_unknown_exception() -> None:
    class CustomError(Exception):
        pass

    assert categorize_exception(CustomError("x")) == ErrorCategory.GENERIC


def test_ccxt_rate_limit_recognised_when_available() -> None:
    ccxt = pytest.importorskip("ccxt")
    assert categorize_exception(ccxt.RateLimitExceeded("429")) == ErrorCategory.RATE_LIMIT


def test_ccxt_timeout_recognised_when_available() -> None:
    ccxt = pytest.importorskip("ccxt")
    assert categorize_exception(ccxt.RequestTimeout("slow")) == ErrorCategory.TIMEOUT


def test_ccxt_ddos_protection_recognised_when_available() -> None:
    ccxt = pytest.importorskip("ccxt")
    assert categorize_exception(ccxt.DDoSProtection("banned")) == ErrorCategory.RATE_LIMIT


def test_rate_limit_recognised_from_message() -> None:
    # mexc reports throttling as a plain ExchangeError, not a typed
    # RateLimitExceeded: {"code":510,"message":"Requests are too frequent..."}.
    mexc_510 = Exception(
        'mexc {"success":false,"code":510,"message":"Requests are too frequent, please try again later"}'
    )
    assert categorize_exception(mexc_510) == ErrorCategory.RATE_LIMIT
    assert categorize_exception(Exception("HTTP 429 Too Many Requests")) == ErrorCategory.RATE_LIMIT
    assert categorize_exception(Exception("Rate limit exceeded")) == ErrorCategory.RATE_LIMIT


# multi-window snapshot


def test_snapshot_window_1h_matches_legacy_snapshot() -> None:
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.RATE_LIMIT, now=_ANCHOR)
    counters.bump("binance", ErrorCategory.TIMEOUT, now=_ANCHOR + timedelta(minutes=30))

    legacy = counters.snapshot(now=_ANCHOR + timedelta(minutes=45))
    windowed = counters.snapshot_window(3600, now=_ANCHOR + timedelta(minutes=45))
    assert windowed == legacy


def test_snapshot_window_24h_includes_old_bumps_minute_window_drops() -> None:
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.GENERIC, now=_ANCHOR)
    # 90 min later - the minute-bucket has already rolled the original bump out.
    later = _ANCHOR + timedelta(minutes=90)

    one_hour = counters.snapshot_window(3600, now=later)
    twenty_four = counters.snapshot_window(24 * 3600, now=later)

    assert one_hour["binance"]["generic"] == 0
    assert twenty_four["binance"]["generic"] == 1


def test_snapshot_window_7d_clamps_to_retention() -> None:
    """Asking for a window wider than 7 d still works (clamped to retention)."""
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.TIMEOUT, now=_ANCHOR)
    way_later = _ANCHOR + timedelta(days=10)
    snap = counters.snapshot_window(7 * 24 * 3600, now=way_later)
    # Retention is 7 d x hourly slots -> ~7 d ago > anchor -> bump rolled out.
    assert snap["binance"]["timeout"] == 0


def test_snapshot_all_windows_returns_all_four_labels() -> None:
    counters = ErrorCounters(["binance"])
    counters.bump("binance", ErrorCategory.RATE_LIMIT, now=_ANCHOR)
    snap = counters.snapshot_all_windows(now=_ANCHOR + timedelta(minutes=10))
    assert set(snap) == {"1h", "4h", "24h", "7d"}
    # The freshly-bumped error should appear in all four windows.
    for label in ("1h", "4h", "24h", "7d"):
        assert snap[label]["binance"]["rate_limit"] == 1
