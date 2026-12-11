"""Tests for CcxtCexSource interval extraction from CCXT API response."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    BinanceCexSource,
    CcxtCexSource,
    MexcCexSource,
    OkxCexSource,
)


def _make_source(name: str = "binance") -> CcxtCexSource:
    """Create a source by exchange name for testing."""
    sources: dict[str, type[CcxtCexSource]] = {
        "binance": BinanceCexSource,
        "okx": OkxCexSource,
        "mexc": MexcCexSource,
    }
    klass = sources.get(name, CcxtCexSource)
    return klass()


class TestExtractIntervalCcxtNormalised:
    """Path 1: CCXT normalised ``interval`` field."""

    def test_string_8h(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": "8h"}) == 8

    def test_string_4h(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": "4h"}) == 4

    def test_string_1h(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": "1h"}) == 1

    def test_int_hours(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": 8}) == 8

    def test_int_seconds(self) -> None:
        """Values > 24 are treated as seconds."""
        src = _make_source()
        assert src._extract_interval({"interval": 28800}) == 8

    def test_int_seconds_4h(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": 14400}) == 4

    def test_float_hours(self) -> None:
        src = _make_source()
        assert src._extract_interval({"interval": 4.0}) == 4


class TestExtractIntervalBinanceFundingIntervalHours:
    """Path 2: Binance ``fundingIntervalHours`` in ``info``."""

    def test_int_value(self) -> None:
        src = _make_source("binance")
        data = {"info": {"fundingIntervalHours": 1}}
        assert src._extract_interval(data) == 1

    def test_string_value(self) -> None:
        """Binance API sometimes returns string."""
        src = _make_source("binance")
        data = {"info": {"fundingIntervalHours": "4"}}
        assert src._extract_interval(data) == 4

    def test_takes_precedence_over_fallback(self) -> None:
        """Without CCXT normalised field, should use info."""
        src = _make_source("binance")
        data = {"info": {"fundingIntervalHours": 1}}
        assert src._extract_interval(data) == 1

    def test_ccxt_normalised_wins_over_info(self) -> None:
        """Path 1 has priority over path 2."""
        src = _make_source("binance")
        data = {"interval": "4h", "info": {"fundingIntervalHours": 8}}
        assert src._extract_interval(data) == 4


class TestExtractIntervalOkxTimestampDelta:
    """Path 3: OKX delta from fundingTimestamp / nextFundingTimestamp."""

    def test_8h_delta(self) -> None:
        src = _make_source("okx")
        data = {
            "fundingTimestamp": 1_000_000_000,
            "nextFundingTimestamp": 1_000_000_000 + 8 * 3_600_000,
        }
        assert src._extract_interval(data) == 8

    def test_4h_delta(self) -> None:
        src = _make_source("okx")
        data = {
            "fundingTimestamp": 1_000_000_000,
            "nextFundingTimestamp": 1_000_000_000 + 4 * 3_600_000,
        }
        assert src._extract_interval(data) == 4

    def test_1h_delta(self) -> None:
        src = _make_source("okx")
        data = {
            "fundingTimestamp": 1_000_000_000,
            "nextFundingTimestamp": 1_000_000_000 + 1 * 3_600_000,
        }
        assert src._extract_interval(data) == 1

    def test_snaps_to_nearest_canonical(self) -> None:
        """Slightly off delta should snap to canonical."""
        src = _make_source("okx")
        # 7.8h delta -> snaps to 8
        data = {
            "fundingTimestamp": 1_000_000_000,
            "nextFundingTimestamp": 1_000_000_000 + int(7.8 * 3_600_000),
        }
        assert src._extract_interval(data) == 8

    def test_ccxt_normalised_wins_over_timestamps(self) -> None:
        src = _make_source("okx")
        data = {
            "interval": "4h",
            "fundingTimestamp": 1_000_000_000,
            "nextFundingTimestamp": 1_000_000_000 + 8 * 3_600_000,
        }
        assert src._extract_interval(data) == 4


class TestExtractIntervalFallback:
    """Path 4: exchange default when API provides nothing."""

    def test_binance_default_8(self) -> None:
        src = _make_source("binance")
        assert src._extract_interval({}) == 8

    def test_okx_default_8(self) -> None:
        src = _make_source("okx")
        assert src._extract_interval({}) == 8

    def test_mexc_default_8(self) -> None:
        src = _make_source("mexc")
        assert src._extract_interval({}) == 8

    def test_unknown_exchange_default_8(self) -> None:
        src = _make_source("some_new_cex")
        assert src._extract_interval({}) == 8

    def test_empty_info_falls_through(self) -> None:
        src = _make_source("binance")
        assert src._extract_interval({"info": {}}) == 8

    def test_none_interval_falls_through(self) -> None:
        src = _make_source("okx")
        assert src._extract_interval({"interval": None, "info": {}}) == 8


class TestExtractIntervalPrefetchCache:
    """Path 3: Prefetched intervals cache (populated at connect time)."""

    def test_uses_prefetched_interval(self) -> None:
        src = _make_source("binance")
        src._prefetched_intervals["AAVEUSDT"] = 1
        # No interval in data, no fundingIntervalHours -> should use cache
        assert src._extract_interval({}, norm_symbol="AAVEUSDT") == 1

    def test_prefetch_1h_token(self) -> None:
        src = _make_source("binance")
        src._prefetched_intervals["XRPUSDT"] = 1
        assert src._extract_interval({"info": {}}, norm_symbol="XRPUSDT") == 1

    def test_prefetch_4h_token(self) -> None:
        src = _make_source("binance")
        src._prefetched_intervals["BTCUSDT"] = 4
        assert src._extract_interval({}, norm_symbol="BTCUSDT") == 4

    def test_ccxt_normalised_wins_over_prefetch(self) -> None:
        """Path 1 has priority over path 3."""
        src = _make_source("binance")
        src._prefetched_intervals["BTCUSDT"] = 1
        assert src._extract_interval({"interval": "8h"}, norm_symbol="BTCUSDT") == 8

    def test_info_wins_over_prefetch(self) -> None:
        """Path 2 has priority over path 3."""
        src = _make_source("binance")
        src._prefetched_intervals["BTCUSDT"] = 1
        data = {"info": {"fundingIntervalHours": 4}}
        assert src._extract_interval(data, norm_symbol="BTCUSDT") == 4

    def test_falls_through_when_symbol_not_in_cache(self) -> None:
        src = _make_source("binance")
        src._prefetched_intervals["AAVEUSDT"] = 1
        # Different symbol -> cache miss -> fallback
        assert src._extract_interval({}, norm_symbol="UNKNOWNUSDT") == 8

    def test_empty_norm_symbol_skips_cache(self) -> None:
        src = _make_source("binance")
        src._prefetched_intervals["BTCUSDT"] = 1
        assert src._extract_interval({}) == 8


class TestParseInterval:
    """Unit tests for the static _parse_interval helper."""

    def test_string_hours(self) -> None:
        assert CcxtCexSource._parse_interval("8h") == 8

    def test_string_hours_uppercase(self) -> None:
        assert CcxtCexSource._parse_interval("4H") == 4

    def test_int_small(self) -> None:
        assert CcxtCexSource._parse_interval(4) == 4

    def test_int_seconds(self) -> None:
        assert CcxtCexSource._parse_interval(3600) == 1

    def test_zero_returns_none(self) -> None:
        assert CcxtCexSource._parse_interval(0) is None

    def test_garbage_string_returns_none(self) -> None:
        assert CcxtCexSource._parse_interval("abc") is None

    def test_empty_string_returns_none(self) -> None:
        assert CcxtCexSource._parse_interval("") is None

    def test_none_returns_none(self) -> None:
        assert CcxtCexSource._parse_interval(None) is None


class TestSnapToCanonical:
    """Unit tests for _snap_to_canonical."""

    @pytest.mark.parametrize(
        ("hours", "expected"),
        [
            (1.0, 1),
            (1.1, 1),
            (2.0, 2),
            (3.5, 4),
            (4.0, 4),
            (6.0, 4),  # equidistant 4 and 8, min picks 4
            (7.9, 8),
            (8.0, 8),
            (10.0, 8),  # closer to 8 than 12
            (11.0, 12),
            (12.0, 12),
            (18.0, 12),  # equidistant 12 and 24, min picks 12
            (24.0, 24),
        ],
    )
    def test_snaps(self, hours: float, expected: int) -> None:
        assert CcxtCexSource._snap_to_canonical(hours) == expected

    def test_zero_returns_none(self) -> None:
        assert CcxtCexSource._snap_to_canonical(0) is None

    def test_negative_returns_none(self) -> None:
        assert CcxtCexSource._snap_to_canonical(-1) is None
