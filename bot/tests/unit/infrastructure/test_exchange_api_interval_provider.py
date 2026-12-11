"""Tests for ExchangeApiIntervalProvider with mock CCXT."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.exchange_api_interval_provider import (
    ExchangeApiIntervalProvider,
    _interval_from_current_period,
    _interval_from_interval_field,
    _interval_from_next_funding,
    _interval_from_timestamps_ms,
    _to_perp_symbol,
)


def _at(day, hour=0):
    base = datetime(2026, 4, day, 0, 0, tzinfo=UTC)
    return base + timedelta(hours=hour)


def _ts_ms(day, hour):
    return int(_at(day, hour).timestamp() * 1000)


class _FakeClock:
    def __init__(self, at):
        self._at = at

    def now(self):
        return self._at

    def advance(self, seconds):
        self._at += timedelta(seconds=seconds)


def _make_history_1h(hours=10):
    return [{"timestamp": _ts_ms(17, h), "fundingRate": -0.0005} for h in range(hours)]


def _make_history_4h(count=6):
    return [{"timestamp": _ts_ms(17, h * 4), "fundingRate": -0.0003} for h in range(count)]


def _make_history_8h(count=6):
    return [{"timestamp": _ts_ms(17, h * 8), "fundingRate": -0.0001} for h in range(count)]


class TestIntervalFromTimestamps:
    def test_1h(self):
        assert _interval_from_timestamps_ms([_ts_ms(17, h) for h in range(10)]) == 1

    def test_4h(self):
        assert _interval_from_timestamps_ms([_ts_ms(17, h * 4) for h in range(6)]) == 4

    def test_8h(self):
        assert _interval_from_timestamps_ms([_ts_ms(17, h * 8) for h in range(6)]) == 8

    def test_outlier_trimmed(self):
        ts = [
            _ts_ms(17, 0),
            _ts_ms(17, 1),
            _ts_ms(17, 2),
            _ts_ms(17, 3),
            _ts_ms(17, 9),
            _ts_ms(17, 10),
            _ts_ms(17, 11),
        ]
        assert _interval_from_timestamps_ms(ts) == 1

    def test_empty(self):
        assert _interval_from_timestamps_ms([]) == 1

    def test_single(self):
        assert _interval_from_timestamps_ms([_ts_ms(17, 0)]) == 1


class TestIntervalFromNextFunding:
    def test_odd_hour_means_1h(self):
        assert _interval_from_next_funding({"nextFundingTimestamp": _ts_ms(17, 15)}) == 1

    def test_2h_aligned(self):
        assert _interval_from_next_funding({"nextFundingTimestamp": _ts_ms(17, 14)}) == 2

    def test_4h_aligned_not_8h(self):
        assert _interval_from_next_funding({"nextFundingTimestamp": _ts_ms(17, 4)}) == 4

    def test_8h_aligned_ambiguous(self):
        assert _interval_from_next_funding({"nextFundingTimestamp": _ts_ms(17, 8)}) is None

    def test_missing(self):
        assert _interval_from_next_funding({}) is None

    def test_interval_field_ms(self):
        assert _interval_from_next_funding({"interval": 7200000}) == 2

    def test_interval_field_str(self):
        assert _interval_from_next_funding({"interval": "8h"}) == 8


class TestToPerp:
    def test_usdt(self):
        ex = type("Ex", (), {"markets": {"SIGN/USDT:USDT": {}}})()
        assert _to_perp_symbol("SIGNUSDT", ex) == "SIGN/USDT:USDT"

    def test_usdc_fallback(self):
        ex = type("Ex", (), {"markets": {"BTC/USDC:USDC": {}}})()
        assert _to_perp_symbol("BTCUSDT", ex) == "BTC/USDC:USDC"

    def test_already_unified(self):
        ex = type("Ex", (), {"markets": {}})()
        assert _to_perp_symbol("BTC/USDT:USDT", ex) == "BTC/USDT:USDT"

    def test_no_match_returns_raw(self):
        ex = type("Ex", (), {"markets": {}})()
        assert _to_perp_symbol("XYZUSDT", ex) == "XYZUSDT"


class TestProvider:
    @pytest.mark.asyncio
    async def test_known_1h(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(17)))
        assert await p.get(Symbol("X"), Exchange("lighter")) == 1

    @pytest.mark.asyncio
    async def test_known_1h_sync(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(17)))
        assert p.get_cached_or_none(Symbol("X"), Exchange("lighter")) == 1

    @pytest.mark.asyncio
    async def test_api_1h(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_make_history_1h())
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        assert await p.get(Symbol("SIGNUSDT"), Exchange("binance")) == 1

    @pytest.mark.asyncio
    async def test_api_4h(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_make_history_4h())
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        assert await p.get(Symbol("SKYAIUSDT"), Exchange("binance")) == 4

    @pytest.mark.asyncio
    async def test_cache_hit(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_make_history_1h())
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        await p.get(Symbol("X"), Exchange("binance"))
        await p.get(Symbol("X"), Exchange("binance"))
        assert mock.fetch_funding_rate_history.call_count == 1

    @pytest.mark.asyncio
    async def test_cache_expires(self):
        clock = _FakeClock(_at(18))
        p = ExchangeApiIntervalProvider(clock=clock, cache_ttl_seconds=60)
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(side_effect=[_make_history_1h(), _make_history_4h()])
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        assert await p.get(Symbol("X"), Exchange("binance")) == 1
        clock.advance(120)
        assert await p.get(Symbol("X"), Exchange("binance")) == 4

    @pytest.mark.asyncio
    async def test_fallback_to_next_funding(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(side_effect=Exception("nope"))
        mock.fetch_funding_rate = AsyncMock(return_value={"nextFundingTimestamp": _ts_ms(17, 15)})
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        assert await p.get(Symbol("X"), Exchange("binance")) == 1

    @pytest.mark.asyncio
    async def test_both_fail_returns_fallback(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(side_effect=Exception("a"))
        mock.fetch_funding_rate = AsyncMock(side_effect=Exception("b"))
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        assert await p.get(Symbol("X"), Exchange("binance")) == 1

    @pytest.mark.asyncio
    async def test_sync_peek_cold(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        assert p.get_cached_or_none(Symbol("X"), Exchange("binance")) is None

    @pytest.mark.asyncio
    async def test_sync_peek_warm(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_make_history_4h())
        mock.close = AsyncMock()
        p._exchanges["okx"] = mock
        await p.get(Symbol("BTC"), Exchange("okx"))
        assert p.get_cached_or_none(Symbol("BTC"), Exchange("okx")) == 4

    @pytest.mark.asyncio
    async def test_audit(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_make_history_1h())
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        await p.get(Symbol("SIGNUSDT"), Exchange("binance"))
        snap = await p.audit()
        assert ("SIGNUSDT", "binance") in snap
        assert snap[("SIGNUSDT", "binance")].interval_hours == 1

    @pytest.mark.asyncio
    async def test_close(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.close = AsyncMock()
        p._exchanges["binance"] = mock
        await p.close()
        mock.close.assert_called_once()


def _history_at(hours):
    """Settlement records at the given hours of day 17."""
    return [{"timestamp": _ts_ms(17, h), "fundingRate": -0.0005} for h in hours]


class TestIntervalFromCurrentPeriod:
    """The gap from the last published settlement to the next announced one."""

    def test_stable_4h(self):
        ts = [_ts_ms(17, h * 4) for h in range(6)]  # ... 20:00
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(18, 0)}) == 4

    def test_stable_1h(self):
        ts = [_ts_ms(17, h) for h in range(10)]  # ... 09:00
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 10)}) == 1

    def test_retime_4h_to_1h_before_any_new_settlement(self):
        """The whole point: the venue announces the change, history has not seen it yet, and we must
        still answer 1h.
        """
        ts = [_ts_ms(17, h * 4) for h in range(6)]  # ... 20:00, all 4h
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 21)}) == 1

    def test_retime_1h_to_4h(self):
        ts = [_ts_ms(17, h) for h in range(10)]  # ... 09:00, all 1h
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 13)}) == 4

    def test_publication_race_on_1h_symbol(self):
        """The 10:00 settlement is announced before it reaches history, stretching the gap to two
        periods.
        """
        ts = [_ts_ms(17, h) for h in range(10)]  # ... 09:00
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 11)}) == 1

    def test_publication_race_on_4h_symbol(self):
        ts = [_ts_ms(17, h * 4) for h in range(6)]  # ... 20:00
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(18, 4)}) == 4

    def test_non_canonical_gap_rejected(self):
        ts = [_ts_ms(17, h) for h in range(10)]  # ... 09:00
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 12)}) is None

    def test_jitter_within_tolerance_still_snaps(self):
        ts = [_ts_ms(17, h * 4) for h in range(6)]  # ... 20:00
        next_ms = _ts_ms(18, 0) + 10 * 60 * 1000  # ten minutes late
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": next_ms}) == 4

    def test_no_next_timestamp(self):
        assert _interval_from_current_period([_ts_ms(17, 0)], {}) is None

    def test_no_history(self):
        assert _interval_from_current_period([], {"nextFundingTimestamp": _ts_ms(17, 1)}) is None

    def test_next_not_after_last(self):
        ts = [_ts_ms(17, h) for h in range(3)]
        assert _interval_from_current_period(ts, {"nextFundingTimestamp": _ts_ms(17, 1)}) is None

    def test_single_settlement_has_no_race_guard(self):
        assert _interval_from_current_period([_ts_ms(17, 0)], {"nextFundingTimestamp": _ts_ms(17, 4)}) == 4


class TestIntervalFromStatedField:
    def test_milliseconds(self):
        assert _interval_from_interval_field({"interval": 14_400_000}) == 4

    def test_string(self):
        assert _interval_from_interval_field({"interval": "8h"}) == 8

    def test_absent(self):
        assert _interval_from_interval_field({}) is None

    def test_non_canonical_rejected(self):
        assert _interval_from_interval_field({"interval": "7h"}) is None

    def test_garbage_rejected(self):
        assert _interval_from_interval_field({"interval": "soon"}) is None


class TestProviderPrefersFreshAnswer:
    """End-to-end ordering through `get`, with both API calls mocked."""

    @staticmethod
    def _provider(history, rate_info, day=18):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(day)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=history)
        mock.fetch_funding_rate = AsyncMock(return_value=rate_info)
        mock.close = AsyncMock()
        p._exchanges["aster"] = mock
        return p

    @pytest.mark.asyncio
    async def test_regression_stale_median_loses_to_current_period(self):
        history = _history_at([0, 4, 8, 12, 16, 20, 24, 28, 29, 30])
        assert _interval_from_timestamps_ms([h["timestamp"] for h in history]) == 4

        p = self._provider(history, {"nextFundingTimestamp": _ts_ms(18, 7)})
        assert await p.get(Symbol("GUSDT"), Exchange("aster")) == 1
        assert (await p.audit())[("GUSDT", "aster")].source == "api_current_period"

    @pytest.mark.asyncio
    async def test_stated_interval_outranks_everything(self):
        p = self._provider(
            _history_at([0, 1, 2, 3, 4]),
            {"interval": "8h", "nextFundingTimestamp": _ts_ms(17, 5)},
        )
        assert await p.get(Symbol("X"), Exchange("aster")) == 8
        assert (await p.audit())[("X", "aster")].source == "api_stated"

    @pytest.mark.asyncio
    async def test_stable_cadence_unchanged(self):
        p = self._provider(_history_at([0, 4, 8, 12, 16, 20]), {"nextFundingTimestamp": _ts_ms(18, 0)})
        assert await p.get(Symbol("X"), Exchange("aster")) == 4

    @pytest.mark.asyncio
    async def test_history_median_still_used_when_venue_is_silent(self):
        p = self._provider(_history_at([0, 4, 8, 12, 16, 20]), {})
        assert await p.get(Symbol("X"), Exchange("aster")) == 4
        assert (await p.audit())[("X", "aster")].source == "api_history"

    @pytest.mark.asyncio
    async def test_both_calls_issued_once_per_cache_window(self):
        p = self._provider(_history_at([0, 4, 8, 12, 16, 20]), {"nextFundingTimestamp": _ts_ms(18, 0)})
        await p.get(Symbol("X"), Exchange("aster"))
        await p.get(Symbol("X"), Exchange("aster"))
        mock = p._exchanges["aster"]
        assert mock.fetch_funding_rate_history.call_count == 1
        assert mock.fetch_funding_rate.call_count == 1

    @pytest.mark.asyncio
    async def test_rate_call_failure_falls_back_to_history(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(return_value=_history_at([0, 4, 8, 12, 16, 20]))
        mock.fetch_funding_rate = AsyncMock(side_effect=Exception("rate limited"))
        mock.close = AsyncMock()
        p._exchanges["aster"] = mock
        assert await p.get(Symbol("X"), Exchange("aster")) == 4

    @pytest.mark.asyncio
    async def test_history_failure_falls_back_to_alignment(self):
        p = ExchangeApiIntervalProvider(clock=_FakeClock(_at(18)))
        mock = AsyncMock()
        mock.fetch_funding_rate_history = AsyncMock(side_effect=Exception("nope"))
        mock.fetch_funding_rate = AsyncMock(return_value={"nextFundingTimestamp": _ts_ms(17, 15)})
        mock.close = AsyncMock()
        p._exchanges["aster"] = mock
        assert await p.get(Symbol("X"), Exchange("aster")) == 1
        assert (await p.audit())[("X", "aster")].source == "api_next_funding"
