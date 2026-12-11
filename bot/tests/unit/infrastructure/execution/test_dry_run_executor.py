"""Unit tests for DryRunExecutor."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.market_quote import MarketQuote
from bot.application.services.maker_execution_policy import (
    LegSpec,
    MakerConfig,
)
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.execution.dry_run_executor import DryRunExecutor


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)
BINANCE = Exchange("binance")
SYM = Symbol("BTCUSDT")


# Fakes


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class FakeQuoteSource:
    """Scripted quote source."""

    def __init__(
        self,
        *,
        exchange: Exchange = BINANCE,
        quotes: Sequence[MarketQuote | BaseException],
    ) -> None:
        self._exchange = exchange
        self._q: list[MarketQuote | BaseException] = list(quotes)
        self._last: MarketQuote | BaseException | None = None
        self.calls = 0

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        self.calls += 1
        if self._q:
            self._last = self._q.pop(0)
        if self._last is None:
            raise AssertionError("FakeQuoteSource: no quotes configured")
        if isinstance(self._last, BaseException):
            raise self._last
        return self._last


def _q(*, bid: str, ask: str, ts: datetime = T0, symbol: Symbol = SYM) -> MarketQuote:
    return MarketQuote(
        symbol=symbol,
        exchange=BINANCE,
        bid=Price(Decimal(bid)),
        ask=Price(Decimal(ask)),
        bid_quantity=Quantity(Decimal(10)),
        ask_quantity=Quantity(Decimal(10)),
        timestamp=ts,
    )


def _leg(*, side: Side = Side.LONG, qty: str = "10", exchange: Exchange = BINANCE) -> LegSpec:
    return LegSpec(
        side=side,
        symbol=SYM,
        exchange=exchange,
        quantity=Quantity(Decimal(qty)),
    )


# Tests: virtual-fill detection


@pytest.mark.asyncio
class TestMakerCross:
    async def test_long_fills_when_ask_drops_to_limit(self) -> None:
        # Profile default offset is 5 bps -> long limit ~ 101 * (1 - 5/10000) = 100.9495.
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),  # init
                _q(bid="100", ask="100.9"),  # first poll - crosses
            ]
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: qs},
            clock=FakeClock(),
            poll_interval_sec=0,
        )

        result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is True
        # Fill recorded at the planned limit price, not the market ask.
        assert result.fills[0].price < Decimal(101)

    async def test_short_fills_when_bid_rises_to_limit(self) -> None:
        # Short limit ~ 100 * (1 + 5/10000) = 100.05.
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),  # init
                _q(bid="100.1", ask="101"),  # bid rose above 100.05 -> cross
            ]
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: qs},
            clock=FakeClock(),
            poll_interval_sec=0,
        )

        result = await ex.execute_leg(_leg(side=Side.SHORT), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert result.fills[0].is_maker is True

    async def test_fills_at_first_crossing_tick(self) -> None:
        """First crossing-tick records the fill - subsequent ticks unobserved."""
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),  # init
                _q(bid="100", ask="100.5"),  # tick 1: crosses immediately
                _q(bid="100", ask="100.4"),  # tick 2 should not run
            ]
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: qs},
            clock=FakeClock(),
            poll_interval_sec=0,
        )

        result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())

        assert result.outcome == "filled"
        assert qs.calls == 2  # init + 1 poll, not 3


@pytest.mark.asyncio
class TestTakerFallback:
    async def test_no_cross_within_timeout_falls_to_taker_at_mid(self) -> None:
        # Quote never crosses -> wait for timeout -> taker fallback.
        clock = FakeClock()
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),  # init
                _q(bid="100", ask="101"),  # tick 1 - no cross
                _q(bid="100", ask="101"),  # tick 2 - no cross (timeout hit)
            ]
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=clock, poll_interval_sec=0)

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(10)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert result.fills[0].is_maker is False
        # Taker fill at mid (=100.5).
        assert result.fills[0].price == Decimal("100.5")


@pytest.mark.asyncio
class TestQuoteSourceErrors:
    async def test_init_quote_error_marks_failed(self) -> None:
        qs = FakeQuoteSource(quotes=[RuntimeError("no quote")])
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "failed"
        assert "quote_source_error" in (result.error or "")

    async def test_poll_quote_error_marks_failed(self) -> None:
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),  # init succeeds
                RuntimeError("ws disconnect"),  # poll fails
            ]
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig())

        assert result.outcome == "failed"
        assert "quote_source_error" in (result.error or "")


@pytest.mark.asyncio
class TestKillSwitch:
    async def test_disabled_synthesizes_taker_at_mid_immediately(self) -> None:
        qs = FakeQuoteSource(quotes=[_q(bid="100", ask="101")])
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(), MakerConfig(enabled=False))

        assert result.outcome == "filled"
        assert result.fallback_count == 1
        assert result.fills[0].is_maker is False
        assert result.fills[0].price == Decimal("100.5")  # mid
        # No additional polls needed beyond the init quote.
        assert qs.calls == 1


@pytest.mark.asyncio
class TestFillIdPrefix:
    async def test_synthetic_fill_id_has_dry_prefix(self) -> None:
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="100.9"),  # crosses
            ]
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())

        assert result.fills[0].exchange_fill_id.startswith("dry-")


# Tests - execute_paired


@pytest.mark.asyncio
class TestPaired:
    async def test_both_legs_fill_as_maker(self) -> None:
        long_qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="100.9"),
            ]
        )
        aster = Exchange("aster")
        short_qs = FakeQuoteSource(
            exchange=aster,
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100.1", ask="101"),
            ],
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: long_qs, aster: short_qs},
            clock=FakeClock(),
            poll_interval_sec=0,
        )

        long_res, short_res = await ex.execute_paired(
            _leg(side=Side.LONG, exchange=BINANCE),
            _leg(side=Side.SHORT, exchange=aster),
            MakerConfig(),
        )

        assert long_res.outcome == "filled"
        assert short_res.outcome == "filled"
        assert long_res.fills[0].is_maker is True
        assert short_res.fills[0].is_maker is True

    async def test_long_fills_first_then_short_escalated_to_taker(self) -> None:
        """Hedge-sync grace expires while short is still waiting -> synthetic taker fallback at mid for
        short.
        """
        clock = FakeClock()
        # Long crosses immediately.
        long_qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="100.9"),  # crosses on first poll
            ]
        )
        aster = Exchange("aster")
        # Short never crosses.
        short_qs = FakeQuoteSource(
            exchange=aster,
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="101"),
                _q(bid="100", ask="101"),
            ],
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: long_qs, aster: short_qs},
            clock=clock,
            poll_interval_sec=0,
        )

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(4)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            long_res, short_res = await ex.execute_paired(
                _leg(side=Side.LONG, exchange=BINANCE),
                _leg(side=Side.SHORT, exchange=aster),
                MakerConfig(),
            )
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert long_res.outcome == "filled"
        assert long_res.fallback_count == 0  # long filled as maker
        assert long_res.fills[0].is_maker is True
        assert short_res.outcome == "filled"
        assert short_res.fallback_count == 1  # short was escalated
        assert short_res.fills[0].is_maker is False

    async def test_short_fills_first_then_long_escalated_to_taker(self) -> None:
        """Mirror - short crosses first, long is the laggard."""
        clock = FakeClock()
        # Long never crosses.
        long_qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="101"),
                _q(bid="100", ask="101"),
            ]
        )
        aster = Exchange("aster")
        # Short crosses immediately.
        short_qs = FakeQuoteSource(
            exchange=aster,
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100.1", ask="101"),  # crosses on first poll
            ],
        )
        ex = DryRunExecutor(
            quote_sources={BINANCE: long_qs, aster: short_qs},
            clock=clock,
            poll_interval_sec=0,
        )

        original_sleep = __import__("asyncio").sleep

        async def fast_sleep(_: float, _clock=clock) -> None:
            _clock.advance(4)
            await original_sleep(0)

        import asyncio as _aio

        _aio.sleep = fast_sleep  # type: ignore[assignment]
        try:
            long_res, short_res = await ex.execute_paired(
                _leg(side=Side.LONG, exchange=BINANCE),
                _leg(side=Side.SHORT, exchange=aster),
                MakerConfig(),
            )
        finally:
            _aio.sleep = original_sleep  # type: ignore[assignment]

        assert short_res.outcome == "filled"
        assert short_res.fallback_count == 0
        assert short_res.fills[0].is_maker is True
        assert long_res.outcome == "filled"
        assert long_res.fallback_count == 1
        assert long_res.fills[0].is_maker is False


# Tests: trade-flow maker-fill model


class _FakeQuoteSourceWithTrades:
    """Like FakeQuoteSource but also serves a configurable trade stream."""

    def __init__(
        self,
        *,
        quotes: Sequence[MarketQuote | BaseException],
        trades_by_call: Sequence[Sequence[object]],
    ) -> None:
        self._q = list(quotes)
        self._t = list(trades_by_call)
        self._last_q: MarketQuote | BaseException | None = None
        self.quote_calls = 0
        self.trade_calls = 0

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        self.quote_calls += 1
        if self._q:
            self._last_q = self._q.pop(0)
        if self._last_q is None:
            raise AssertionError("no quotes configured")
        if isinstance(self._last_q, BaseException):
            raise self._last_q
        return self._last_q

    async def get_recent_trades(
        self,
        symbol: Symbol,
        *,
        since: datetime,
        limit: int = 50,
    ) -> list[object]:
        self.trade_calls += 1
        if not self._t:
            return []
        # Repeat last batch if we run out - matches the static-feed scenario.
        return list(self._t.pop(0) if self._t else [])


def _trade(price: str, *, offset_s: int = 0) -> object:
    from bot.application.dto.public_trade import PublicTrade

    return PublicTrade(
        symbol=SYM,
        exchange=BINANCE,
        price=Decimal(price),
        timestamp=T0 + timedelta(seconds=offset_s),
    )


@pytest.mark.asyncio
class TestTradeFlowMakerFill:
    async def test_long_fills_when_trade_strictly_below_limit(self) -> None:
        """A public sell at price < our LONG limit (we improved bid) means someone aggressed at our
        improved level -> maker fill.
        """
        qs = _FakeQuoteSourceWithTrades(
            quotes=[
                _q(bid="100", ask="101"),  # init: limit ~ 100.9495 (101 * (1 - 5bps))
                _q(bid="100", ask="101"),  # poll 1: BBO unchanged
            ],
            trades_by_call=[
                # Poll 1: a trade went off at 100.94 (strictly below limit) ->
                # someone sold into our improved bid -> maker fill.
                [_trade("100.94", offset_s=1)],
            ],
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())

        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert result.fills[0].is_maker is True
        # Filled at the limit price, not the trade price.
        assert result.fills[0].price < Decimal(101)

    async def test_short_fills_when_trade_strictly_above_limit(self) -> None:
        """A buy at price > our SHORT limit -> maker fill."""
        qs = _FakeQuoteSourceWithTrades(
            quotes=[
                _q(bid="100", ask="101"),  # init: short limit ~ 100.05
                _q(bid="100", ask="101"),  # poll 1: BBO unchanged
            ],
            trades_by_call=[
                [_trade("100.06", offset_s=1)],  # strictly above 100.05 -> cross
            ],
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(side=Side.SHORT), MakerConfig())

        assert result.outcome == "filled"
        assert result.fills[0].is_maker is True

    async def test_long_no_fill_when_trades_at_or_above_limit(self) -> None:
        """Strict gate: trade exactly at our limit doesn't fill (queue-front assumption is too
        optimistic for a model).
        """
        qs = _FakeQuoteSourceWithTrades(
            quotes=[
                # At default offset=1bps from ask=101, limit ~ 100.9899.
                _q(bid="100", ask="101"),  # init
                _q(bid="100", ask="101"),  # poll 1 (no quote cross either)
            ],
            trades_by_call=[
                # Trade exactly at limit + trade above limit -> neither counts
                # strict.
                [_trade("100.9899", offset_s=1), _trade("100.99", offset_s=1)],
            ],
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        # Need a clock that advances so timeout eventually trips.
        clock = FakeClock()

        async def _advancing_sleep(_: float) -> None:
            clock.advance(2)  # poll_interval=0 but we'll advance time anyway

        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=clock, poll_interval_sec=0)

        import asyncio as _aio

        orig_sleep = _aio.sleep
        _aio.sleep = _advancing_sleep  # type: ignore[assignment]
        try:
            result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())
        finally:
            _aio.sleep = orig_sleep  # type: ignore[assignment]

        assert result.outcome == "filled"
        assert result.fills[0].is_maker is False  # taker fallback


@pytest.mark.asyncio
class TestTradeFlowFallback:
    """Quote sources without get_recent_trades still work via BBO-cross fallback."""

    async def test_bbo_cross_still_fires_when_no_trade_flow(self) -> None:
        # Use the original FakeQuoteSource (no get_recent_trades method).
        qs = FakeQuoteSource(
            quotes=[
                _q(bid="100", ask="101"),
                _q(bid="100", ask="100.9"),  # BBO cross
            ]
        )
        ex = DryRunExecutor(quote_sources={BINANCE: qs}, clock=FakeClock(), poll_interval_sec=0)

        result = await ex.execute_leg(_leg(side=Side.LONG), MakerConfig())

        assert result.outcome == "filled"
        assert result.fills[0].is_maker is True
