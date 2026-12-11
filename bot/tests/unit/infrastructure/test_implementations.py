"""Tests for infrastructure implementations (non-persistence)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderRequest, OrderType
from bot.application.ports.notifier import Severity
from bot.domain.events.base import DomainEvent
from bot.domain.events.position_events import PositionOpened
from bot.domain.services.config import FeeSchedule
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import FeeRate, SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.clock.system_clock import SystemClock
from bot.infrastructure.events.in_memory_event_bus import InMemoryEventBus
from bot.infrastructure.exchanges.dry_run_gateway import DryRunExchangeGateway
from bot.infrastructure.fees.config_fee_provider import ConfigFeeProvider
from bot.infrastructure.liquidity.null_liquidity_checker import NullLiquidityChecker
from bot.infrastructure.notifications.notifiers import LogNotifier, NullNotifier


# SystemClock


class TestSystemClock:
    def test_returns_utc_aware_datetime(self):
        clock = SystemClock()
        now = clock.now()
        assert now.tzinfo is not None
        assert now.tzinfo == UTC

    def test_monotonic_ish(self):
        clock = SystemClock()
        a = clock.now()
        b = clock.now()
        assert b >= a


# InMemoryEventBus


class TestInMemoryEventBus:
    @pytest.mark.asyncio
    async def test_handler_receives_published_event(self):
        bus = InMemoryEventBus()
        received = []
        bus.subscribe(PositionOpened, lambda e: received.append(e))

        event = PositionOpened(
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            position_id="p1",
            symbol=Symbol("BTC"),
            pair=ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
            long_entry_price=Price.of("60000"),
            short_entry_price=Price.of("60010"),
            long_quantity=Quantity(Decimal("0.1")),
            short_quantity=Quantity(Decimal("-0.1")),
            entry_slippage=SlippagePct.zero(),
        )
        await bus.publish([event])
        assert len(received) == 1
        assert received[0].position_id == "p1"

    @pytest.mark.asyncio
    async def test_unsubscribed_event_type_is_ignored(self):
        bus = InMemoryEventBus()
        received = []
        bus.subscribe(PositionOpened, lambda e: received.append(e))

        # Publish a DomainEvent base (not PositionOpened)
        base_event = DomainEvent(occurred_at=datetime(2026, 1, 1, tzinfo=UTC))
        await bus.publish([base_event])
        assert received == []

    @pytest.mark.asyncio
    async def test_handler_exception_does_not_break_other_handlers(self):
        bus = InMemoryEventBus()
        ok = []

        def bad_handler(e):
            raise RuntimeError("boom")

        bus.subscribe(PositionOpened, bad_handler)
        bus.subscribe(PositionOpened, lambda e: ok.append(e))

        event = PositionOpened(
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            position_id="p1",
            symbol=Symbol("BTC"),
            pair=ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
            long_entry_price=Price.of("1"),
            short_entry_price=Price.of("1"),
            long_quantity=Quantity(Decimal("1")),
            short_quantity=Quantity(Decimal("-1")),
            entry_slippage=SlippagePct.zero(),
        )
        await bus.publish([event])
        assert len(ok) == 1

    @pytest.mark.asyncio
    async def test_async_handler_supported(self):
        bus = InMemoryEventBus()
        received = []

        async def async_handler(e):
            received.append(e)

        bus.subscribe(PositionOpened, async_handler)
        event = PositionOpened(
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            position_id="p1",
            symbol=Symbol("BTC"),
            pair=ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
            long_entry_price=Price.of("1"),
            short_entry_price=Price.of("1"),
            long_quantity=Quantity(Decimal("1")),
            short_quantity=Quantity(Decimal("-1")),
            entry_slippage=SlippagePct.zero(),
        )
        await bus.publish([event])
        assert len(received) == 1


# ConfigFeeProvider


class TestConfigFeeProvider:
    def test_returns_configured_schedule(self):
        provider = ConfigFeeProvider(
            {
                Exchange("binance"): FeeSchedule(
                    maker=FeeRate.from_bps(2),
                    taker=FeeRate.from_bps(4),
                )
            },
        )
        sched = provider.get_fees(Exchange("binance"))
        assert sched.taker.fraction == Decimal("0.0004")

    def test_returns_default_for_unknown_exchange(self):
        provider = ConfigFeeProvider({})
        sched = provider.get_fees(Exchange("unknown"))
        assert sched.taker.fraction > 0

    def test_from_raw_config_parses_legacy_format(self):
        cfg = {
            "dex_maker_fees": {"aster": 0.0001, "lighter": 0.0},
            "dex_taker_fees": {"aster": 0.00045, "lighter": 0.0},
            "cex_taker_fees": {"okx": 0.0005, "binance": 0.0004},
        }
        provider = ConfigFeeProvider.from_raw_config(cfg)
        assert provider.get_fees(Exchange("aster")).taker.fraction == Decimal("0.00045")
        assert provider.get_fees(Exchange("lighter")).taker.fraction == Decimal("0")
        assert provider.get_fees(Exchange("binance")).taker.fraction == Decimal("0.0004")
        assert provider.get_fees(Exchange("okx")).taker.fraction == Decimal("0.0005")
        # CEX maker defaults to 2 bps
        assert provider.get_fees(Exchange("binance")).maker.fraction == Decimal("0.0002")


# DryRunExchangeGateway


class _StubQuoteSource:
    """Minimal quote source for testing DryRunExchangeGateway."""

    def __init__(self, bid: str = "60000", ask: str = "60020"):
        self._bid = bid
        self._ask = ask

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        return MarketQuote(
            symbol=symbol,
            exchange=Exchange("test"),
            bid=Price(Decimal(self._bid)),
            ask=Price(Decimal(self._ask)),
            bid_quantity=Quantity(Decimal("10")),
            ask_quantity=Quantity(Decimal("10")),
            timestamp=datetime(2026, 4, 16, 12, 0, tzinfo=UTC),
        )


class TestDryRunExchangeGateway:
    def _make(self, bid="60000", ask="60020"):
        fees = ConfigFeeProvider(
            {
                Exchange("test"): FeeSchedule(
                    maker=FeeRate.from_bps(2),
                    taker=FeeRate.from_bps(5),
                )
            },
        )
        return DryRunExchangeGateway(
            exchange_name=Exchange("test"),
            quote_source=_StubQuoteSource(bid=bid, ask=ask),
            fee_provider=fees,
        )

    @pytest.mark.asyncio
    async def test_market_buy_fills_at_ask(self):
        gw = self._make(ask="60020")
        result = await gw.place_order(
            OrderRequest(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("test"),
                side=Side.LONG,
                quantity=Quantity(Decimal("0.1")),
                order_type=OrderType.MARKET,
            )
        )
        assert result.is_filled
        assert result.fill_price.value == Decimal("60020")

    @pytest.mark.asyncio
    async def test_market_sell_fills_at_bid(self):
        gw = self._make(bid="60000")
        result = await gw.place_order(
            OrderRequest(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("test"),
                side=Side.SHORT,
                quantity=Quantity(Decimal("0.1")),
                order_type=OrderType.MARKET,
            )
        )
        assert result.is_filled
        assert result.fill_price.value == Decimal("60000")

    @pytest.mark.asyncio
    async def test_limit_fills_at_limit_price(self):
        gw = self._make()
        result = await gw.place_order(
            OrderRequest(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange("test"),
                side=Side.LONG,
                quantity=Quantity(Decimal("0.1")),
                order_type=OrderType.LIMIT,
                limit_price=Price.of("59990"),
            )
        )
        assert result.fill_price.value == Decimal("59990")

    @pytest.mark.asyncio
    async def test_fees_computed_from_provider(self):
        gw = self._make(ask="100")
        result = await gw.place_order(
            OrderRequest(
                symbol=Symbol("X"),
                exchange=Exchange("test"),
                side=Side.LONG,
                quantity=Quantity(Decimal("1")),
                order_type=OrderType.MARKET,
            )
        )
        # taker 5 bps on notional 100*1 = 100: 100 * 0.0005 = 0.05
        assert result.fees_paid.amount == Decimal("0.05")

    @pytest.mark.asyncio
    async def test_simulated_funding(self):
        gw = self._make()
        gw.simulate_funding(Symbol("BTCUSDT"), Money.usd("2.5"))
        gw.simulate_funding(Symbol("BTCUSDT"), Money.usd("1.0"))
        funding = await gw.get_funding_payment_since(symbol=Symbol("BTCUSDT"), since_exchange_order_id="")
        assert funding.amount == Decimal("3.5")

    @pytest.mark.asyncio
    async def test_get_quote_delegates_to_source(self):
        gw = self._make(bid="50000", ask="50010")
        q = await gw.get_quote(Symbol("ETHUSDT"))
        assert q.bid.value == Decimal("50000")
        assert q.ask.value == Decimal("50010")


# Notifiers


class TestNotifiers:
    @pytest.mark.asyncio
    async def test_null_notifier_does_not_raise(self):
        n = NullNotifier()
        await n.send(severity=Severity.ERROR, message="boom")

    @pytest.mark.asyncio
    async def test_log_notifier_does_not_raise(self):
        n = LogNotifier()
        await n.send(severity=Severity.WARNING, message="something")


# NullLiquidityChecker


class TestNullLiquidityChecker:
    @pytest.mark.asyncio
    async def test_always_returns_one(self):
        checker = NullLiquidityChecker()
        score = await checker.score(
            symbol=Symbol("BTCUSDT"),
            pair=ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
            notional_usd=Decimal("600"),
        )
        assert score.fraction == Decimal(1)

    def test_has_no_book_so_the_scorer_keeps_the_static_table(self):
        assert NullLiquidityChecker().leg_book(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster")) is None
