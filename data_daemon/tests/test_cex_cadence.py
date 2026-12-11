"""Cadence-derived funding intervals (the 100%-guarantee forward fix)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import BinanceCexSource, BybitCexSource


H = 3_600_000


def _hist(interval_h: int, n: int = 12, start: int = 1_780_000_000_000) -> list[dict]:
    return [{"timestamp": start + i * interval_h * H} for i in range(n)]


def _source() -> BybitCexSource:
    return BybitCexSource()


class TestExtractIntervalStep0:
    def test_the_venues_fresh_word_beats_a_stale_derivation(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4
        assert src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT") == 8

    def test_the_cache_still_answers_when_the_venue_says_nothing(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4
        assert src._extract_interval({}, norm_symbol="AAVEUSDT") == 4

    def test_no_cadence_falls_back_to_chain(self) -> None:
        src = _source()
        assert src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT") == 8

    def test_disabled_flag_ignores_cache(self) -> None:
        src = _source()
        src.cadence_derivation_enabled = False
        src._cadence_intervals["AAVEUSDT"] = 4
        assert src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT") == 8


class TestDeriveSymbolCadence:
    @pytest.mark.asyncio
    async def test_derives_from_history(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=_hist(4))
        assert await src._derive_symbol_cadence("AAVE/USDT:USDT") == 4

    @pytest.mark.asyncio
    async def test_fetch_error_returns_none(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(side_effect=RuntimeError("rate limited"))
        assert await src._derive_symbol_cadence("AAVE/USDT:USDT") is None

    @pytest.mark.asyncio
    async def test_insufficient_history_returns_none(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=_hist(4, n=3))
        assert await src._derive_symbol_cadence("AAVE/USDT:USDT") is None

    @pytest.mark.asyncio
    async def test_skips_rows_without_timestamp(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        hist = [*_hist(8), "junk", {"no_ts": 1}]
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=hist)
        assert await src._derive_symbol_cadence("BCH/USDT:USDT") == 8


class TestRefreshCadenceSlice:
    @pytest.mark.asyncio
    async def test_populates_cache_for_slice(self) -> None:
        src = _source()
        src.cadence_slice = 2
        src._exchange = AsyncMock()
        # AAVE settles 4h, BCH 8h
        per = {"AAVE/USDT:USDT": _hist(4), "BCH/USDT:USDT": _hist(8)}

        async def fake(sym, limit):
            return per[sym]

        src._exchange.fetch_funding_rate_history = AsyncMock(side_effect=fake)
        raw = {"AAVE/USDT:USDT": {}, "BCH/USDT:USDT": {}}
        # first pass only stages to pending (corroboration); not yet trusted
        await src._refresh_cadence_slice(raw)
        assert src._cadence_intervals == {}
        assert src._cadence_pending == {"AAVEUSDT": 4, "BCHUSDT": 8}
        # second consecutive identical derivation promotes both
        await src._refresh_cadence_slice(raw)
        assert src._cadence_intervals == {"AAVEUSDT": 4, "BCHUSDT": 8}

    @pytest.mark.asyncio
    async def test_round_robin_advances_cursor(self) -> None:
        src = _source()
        src.cadence_slice = 1
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=_hist(4))
        # 3 symbols, slice=1: three ticks cover all once (cursor wraps), then 3
        # more ticks confirm each -> trusted
        raw = {f"{b}/USDT:USDT": {} for b in ("AAA", "BBB", "CCC")}
        for _ in range(6):
            await src._refresh_cadence_slice(raw)
        assert set(src._cadence_intervals) == {"AAAUSDT", "BBBUSDT", "CCCUSDT"}
        assert src._cadence_cursor == 0  # wrapped back

    @pytest.mark.asyncio
    async def test_disabled_does_not_fetch(self) -> None:
        src = _source()
        src.cadence_derivation_enabled = False
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=_hist(4))
        await src._refresh_cadence_slice({"AAVE/USDT:USDT": {}})
        src._exchange.fetch_funding_rate_history.assert_not_awaited()
        assert src._cadence_intervals == {}

    @pytest.mark.asyncio
    async def test_no_exchange_is_noop(self) -> None:
        src = _source()
        src._exchange = None
        await src._refresh_cadence_slice({"AAVE/USDT:USDT": {}})  # no raise
        assert src._cadence_intervals == {}

    @pytest.mark.asyncio
    async def test_empty_raw_is_noop(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(return_value=_hist(4))
        await src._refresh_cadence_slice({})
        src._exchange.fetch_funding_rate_history.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_symbol_left_uncached(self) -> None:
        src = _source()
        src._exchange = AsyncMock()
        src._exchange.fetch_funding_rate_history = AsyncMock(side_effect=RuntimeError("boom"))
        await src._refresh_cadence_slice({"AAVE/USDT:USDT": {}})
        assert src._cadence_intervals == {}  # stays empty, no crash


class TestCorroborate:
    def test_two_consecutive_agreeing_promote(self) -> None:
        src = _source()
        src._corroborate("AAVEUSDT", 8)
        assert src._cadence_intervals == {} and src._cadence_pending == {"AAVEUSDT": 8}
        src._corroborate("AAVEUSDT", 8)
        assert src._cadence_intervals == {"AAVEUSDT": 8} and src._cadence_pending == {}

    def test_none_is_ignored(self) -> None:
        src = _source()
        src._corroborate("AAVEUSDT", None)
        assert src._cadence_intervals == {} and src._cadence_pending == {}

    def test_one_off_glitch_between_clean_reads_never_promotes(self) -> None:
        # AAVE trusted at 8h; a lone glitch derives 4h, then a clean 8h read.
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 8
        src._corroborate("AAVEUSDT", 4)  # glitch -> pending only
        assert src._cadence_intervals["AAVEUSDT"] == 8 and src._cadence_pending == {"AAVEUSDT": 4}
        src._corroborate("AAVEUSDT", 8)  # clean reaffirmation clears stale pending
        assert src._cadence_intervals["AAVEUSDT"] == 8 and src._cadence_pending == {}
        src._corroborate("AAVEUSDT", 4)  # a later, NON-consecutive glitch: still not trusted
        assert src._cadence_intervals["AAVEUSDT"] == 8

    def test_genuine_change_adopted_after_confirmation(self) -> None:
        # LAB really switches 4h -> 1h: adopted only once confirmed.
        src = _source()
        src._cadence_intervals["LABUSDT"] = 4
        src._corroborate("LABUSDT", 1)
        assert src._cadence_intervals["LABUSDT"] == 4  # not yet
        src._corroborate("LABUSDT", 1)
        assert src._cadence_intervals["LABUSDT"] == 1  # confirmed

    def test_reaffirm_trusted_value_is_noop(self) -> None:
        src = _source()
        src._cadence_intervals["BTCUSDT"] = 8
        src._corroborate("BTCUSDT", 8)
        assert src._cadence_intervals == {"BTCUSDT": 8} and src._cadence_pending == {}


class TestCadenceLagOnAReTimedSymbol:
    def test_a_contradiction_drops_the_stale_derivation(self) -> None:
        """The venue re-times a symbol the moment its funding goes extreme - which is the moment the
        scanner reaches for it.
        """
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4

        assert src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT") == 8
        assert "AAVEUSDT" not in src._cadence_intervals
        assert "AAVEUSDT" in src._cadence_recheck

    def test_a_contradiction_queues_the_symbol_for_immediate_re_derivation(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4

        src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT")

        assert "AAVEUSDT" in src._cadence_recheck

    def test_agreement_leaves_the_queue_alone(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4

        src._extract_interval({"interval": "4h"}, norm_symbol="AAVEUSDT")

        assert src._cadence_recheck == set()

    def test_silence_is_not_disagreement(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4

        assert src._extract_interval({}, norm_symbol="AAVEUSDT") == 4
        assert src._cadence_recheck == set()

    def test_a_derivation_the_venue_confirms_is_trusted_at_once(self) -> None:
        # Two independent sources already agree - settlement spacing and the
        # venue's own statement.
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 1

        src._corroborate("AAVEUSDT", 4, stated=4)

        assert src._cadence_intervals["AAVEUSDT"] == 4
        assert "AAVEUSDT" not in src._cadence_pending

    def test_a_derivation_the_venue_contradicts_still_waits_for_a_second_pass(self) -> None:
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 1

        src._corroborate("AAVEUSDT", 4, stated=8)

        assert src._cadence_intervals["AAVEUSDT"] == 1  # unchanged
        assert src._cadence_pending["AAVEUSDT"] == 4  # awaiting corroboration


class TestOutOfBandVenueStatement:
    def _binance(self) -> BinanceCexSource:
        return BinanceCexSource()

    def test_prefetched_interval_is_the_venues_word_when_the_payload_is_silent(self) -> None:
        src = self._binance()
        src._cadence_intervals["ONGUSDT"] = 4
        src._prefetched_intervals["ONGUSDT"] = 1

        assert src._extract_interval({}, norm_symbol="ONGUSDT") == 1
        assert "ONGUSDT" in src._cadence_recheck
        assert "ONGUSDT" not in src._cadence_intervals  # stale derivation dropped

    def test_the_derivation_still_has_to_earn_its_place_back(self) -> None:
        src = self._binance()
        src._cadence_intervals["ONGUSDT"] = 4
        src._prefetched_intervals["ONGUSDT"] = 1

        src._extract_interval({}, norm_symbol="ONGUSDT")

        assert src._cadence_intervals == {} and src._cadence_pending == {}

    def test_agreement_between_prefetch_and_cache_changes_nothing(self) -> None:
        src = self._binance()
        src._cadence_intervals["BTCUSDT"] = 8
        src._prefetched_intervals["BTCUSDT"] = 8

        assert src._extract_interval({}, norm_symbol="BTCUSDT") == 8
        assert src._cadence_recheck == set()
        assert src._cadence_intervals == {"BTCUSDT": 8}

    def test_a_symbol_the_prefetch_never_saw_leaves_the_cache_alone(self) -> None:
        """Silence is still not disagreement - the two-zeros rule."""
        src = self._binance()
        src._cadence_intervals["ONGUSDT"] = 4

        assert src._extract_interval({}, norm_symbol="ONGUSDT") == 4
        assert src._cadence_recheck == set()

    def test_an_inline_speaking_venue_gets_the_same_rule(self) -> None:
        """One rule for every venue: the transport differs, the meaning does not. bybit's inline field
        is refreshed per tick too (interval_from_market_metadata -> _maybe_refresh_intervals).
        """
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4

        assert src._extract_interval({"interval": "8h"}, norm_symbol="AAVEUSDT") == 8
        assert "AAVEUSDT" in src._cadence_recheck

    def test_the_prefetch_speaks_for_every_venue_that_fills_it(self) -> None:
        """bitget is the second silent-payload venue (info.fundInterval via markets, re-read every
        tick).
        """
        src = _source()
        src._cadence_intervals["AAVEUSDT"] = 4
        src._prefetched_intervals["AAVEUSDT"] = 1

        assert src._extract_interval({}, norm_symbol="AAVEUSDT") == 1
        assert "AAVEUSDT" in src._cadence_recheck

    def test_a_venue_the_derivation_keeps_refuting_stops_being_believed(self) -> None:
        src = _source()
        src._cadence_intervals["LABUSDT"] = 1

        # Two derivations in a row disagree with what the venue keeps saying.
        src._corroborate("LABUSDT", 1, stated=4)
        src._corroborate("LABUSDT", 1, stated=4)

        assert src._venue_word_conflicts["LABUSDT"] == 2
        assert src._extract_interval({"interval": "4h"}, norm_symbol="LABUSDT") == 1
        assert src._cadence_intervals["LABUSDT"] == 1  # derivation kept
        assert "LABUSDT" in src._cadence_recheck  # still re-checked

    def test_one_refutation_is_not_enough_to_distrust(self) -> None:
        src = _source()
        src._cadence_intervals["LABUSDT"] = 1
        src._corroborate("LABUSDT", 1, stated=4)

        assert src._extract_interval({"interval": "4h"}, norm_symbol="LABUSDT") == 4

    def test_agreement_clears_the_tally(self) -> None:
        src = _source()
        src._corroborate("LABUSDT", 1, stated=4)
        src._corroborate("LABUSDT", 4, stated=4)

        assert src._venue_word_conflicts["LABUSDT"] == 0

    def test_with_no_cache_the_prefetch_still_answers_through_the_normal_chain(self) -> None:
        src = self._binance()
        src._prefetched_intervals["ONGUSDT"] = 1

        assert src._extract_interval({}, norm_symbol="ONGUSDT") == 1
