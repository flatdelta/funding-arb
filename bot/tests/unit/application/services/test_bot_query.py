from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.market_quote import MarketQuote
from bot.application.services.bot_query import BotQueryService
from bot.application.settings import (
    AppSettings,
    DatabaseSettings,
    DataSettings,
    TelegramSettings,
)
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.tests.unit.application._fakes.ports import FakeExchangeGateway


# Helpers


def _settings() -> AppSettings:
    return AppSettings(
        dry_run=True,
        max_positions=3,
        max_per_exchange=2,
        cooldown_same_symbol_sec=0,
        position_size_usd=Decimal("600"),
        leverage=Decimal("4"),
        scan_interval_sec=60,
        monitor_interval_sec=30,
        trading_dex=(Exchange("aster"),),
        trading_cex=(Exchange("binance"),),
        log_file="logs/bot.log",
        min_live_spread_hourly=Decimal("0.0001"),
        min_entry_score=Decimal("0.4"),
        telegram=TelegramSettings(),
        data=DataSettings(),
        database=DatabaseSettings(),
    )


def _make_position(
    *,
    symbol: str,
    long_exch: str,
    short_exch: str,
    long_entry: str,
    short_entry: str,
    long_ref: str | None = None,
    short_ref: str | None = None,
    qty: str = "10",
    funding: str = "0",
    fees: str = "0",
) -> Position:
    """Construct a Position in OPEN state with the given fills."""
    pair = ExchangePair(
        long_exchange=Exchange(long_exch),
        short_exchange=Exchange(short_exch),
        dex_side=ExchangeKind.DEX,
    )
    pos = Position(id=PositionId(f"pos-{symbol}"), symbol=Symbol(symbol), pair=pair)
    pos._state = PositionState.OPEN
    pos._opened_at = datetime(2026, 4, 28, 9, 0, tzinfo=UTC)
    pos._long_leg = LegFill(
        exchange=long_exch,
        side=Side.LONG,
        quantity=Quantity(Decimal(qty)),
        price=Price.of(long_entry),
        reference_price=Price.of(long_ref) if long_ref is not None else None,
    )
    pos._short_leg = LegFill(
        exchange=short_exch,
        side=Side.SHORT,
        quantity=Quantity(-Decimal(qty)),
        price=Price.of(short_entry),
        reference_price=Price.of(short_ref) if short_ref is not None else None,
    )
    pos._funding_received = Money(Decimal(funding))
    pos._fees_paid = Money(Decimal(fees))
    pos._entry_slippage = SlippagePct.zero()
    pos._events = []
    return pos


def _quote(symbol: str, exch: str, bid: str, ask: str) -> MarketQuote:
    return MarketQuote(
        symbol=Symbol(symbol),
        exchange=Exchange(exch),
        bid=Price.of(bid),
        ask=Price.of(ask),
        bid_quantity=Quantity(Decimal(1000)),
        ask_quantity=Quantity(Decimal(1000)),
        timestamp=datetime(2026, 4, 28, 12, 0, tzinfo=UTC),
    )


class _StubPositionRepo:
    """Just enough of PositionRepository for the query service to read."""

    def __init__(self, positions: list[Position]) -> None:
        self._positions = positions

    async def list_open(self) -> list[Position]:
        return list(self._positions)


# Tests


class TestStatusSummaryHappyPath:
    @pytest.mark.asyncio
    async def test_basis_fetched_and_summed(self):
        # Two positions, both with quotes available.
        pos1 = _make_position(
            symbol="ABCUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100",
            short_entry="100",
            funding="2.50",
            fees="1.00",
        )
        pos2 = _make_position(
            symbol="DEFUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="50",
            short_entry="50",
            qty="20",
            funding="0.50",
            fees="0.30",
        )
        aster_gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        aster_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "aster", "104", "106")  # mid=105
        aster_gw.quotes[Symbol("DEFUSDT")] = _quote("DEFUSDT", "aster", "50.4", "50.6")  # mid=50.5
        binance_gw = FakeExchangeGateway(exchange_name=Exchange("binance"))
        binance_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "binance", "103", "105")  # mid=104
        binance_gw.quotes[Symbol("DEFUSDT")] = _quote("DEFUSDT", "binance", "50.2", "50.4")  # mid=50.3

        svc = BotQueryService(
            positions=_StubPositionRepo([pos1, pos2]),
            settings=_settings(),
            gateways={Exchange("aster"): aster_gw, Exchange("binance"): binance_gw},
        )

        out = await svc.status_summary(
            started_at=datetime.now(UTC) - timedelta(hours=1),
            total_opened=5,
            total_closed=3,
            consecutive_errors=0,
        )
        # pos1 basis: (105-100)*10 + (100-104)*10 = 50 - 40 = 10 pos2 basis:
        # (50.5-50)*20 + (50-50.3)*20 = 10 - 6 = 4 total basis = 14, fund = 3.0,
        # fees = 1.30, net = 14 + 3 - 1.30 = 15.70
        assert "Basis: $+14.00" in out
        assert "Fund: $+3.00" in out
        assert "NET: $+15.70" in out
        # Quote-fetch failure path should not have triggered.
        assert "n/a" not in out


class TestStatusSummaryDegradation:
    @pytest.mark.asyncio
    async def test_no_gateways_renders_n_a(self):
        # Tests / minimal deployments may construct the service without
        # gateways.
        pos = _make_position(
            symbol="ABCUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100",
            short_entry="100",
            funding="2.50",
            fees="0.50",
        )
        svc = BotQueryService(
            positions=_StubPositionRepo([pos]),
            settings=_settings(),
            gateways=None,
        )
        out = await svc.status_summary(
            started_at=datetime.now(UTC),
            total_opened=1,
            total_closed=0,
            consecutive_errors=0,
        )
        assert "Basis: n/a" in out
        # Net falls back to fund - fees when basis can't be computed.
        assert "NET: $+2.00" in out

    @pytest.mark.asyncio
    async def test_partial_quote_failure_skips_that_position(self):
        # One position quotable on both legs, one missing the short leg.
        pos_ok = _make_position(
            symbol="ABCUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100",
            short_entry="100",
        )
        pos_partial = _make_position(
            symbol="GHIUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="200",
            short_entry="200",
        )
        aster_gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        aster_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "aster", "104", "106")
        aster_gw.quotes[Symbol("GHIUSDT")] = _quote("GHIUSDT", "aster", "210", "212")
        binance_gw = FakeExchangeGateway(exchange_name=Exchange("binance"))
        binance_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "binance", "103", "105")
        # NOTE: no GHIUSDT quote on binance -> get_quote raises -> graceful degrade

        svc = BotQueryService(
            positions=_StubPositionRepo([pos_ok, pos_partial]),
            settings=_settings(),
            gateways={Exchange("aster"): aster_gw, Exchange("binance"): binance_gw},
        )
        out = await svc.positions_detail()
        # Healthy position gets its basis line.
        assert "ABCUSDT" in out
        assert "Basis: $+10.00" in out
        # Broken position prints n/a, doesn't fail the whole command.
        assert "GHIUSDT" in out
        assert "Basis: n/a" in out


class TestPositionsDetailSlippage:
    @pytest.mark.asyncio
    async def test_slippage_line_uses_persisted_reference(self):
        # Reference prices come from the persisted LegFill.
        pos_with_ref = _make_position(
            symbol="ABCUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100.5",  # filled at 100.5
            short_entry="99.5",  # filled at 99.5
            long_ref="100",  # expected 100 -> 0.5% slippage on long
            short_ref="100",  # expected 100, sold at 99.5 -> 0.5% on short
        )
        pos_legacy = _make_position(
            symbol="LEGACYUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100",
            short_entry="100",
            long_ref=None,  # no reference (pre-migration)
            short_ref=None,
        )
        aster_gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        aster_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "aster", "100", "100")
        aster_gw.quotes[Symbol("LEGACYUSDT")] = _quote("LEGACYUSDT", "aster", "100", "100")
        binance_gw = FakeExchangeGateway(exchange_name=Exchange("binance"))
        binance_gw.quotes[Symbol("ABCUSDT")] = _quote("ABCUSDT", "binance", "100", "100")
        binance_gw.quotes[Symbol("LEGACYUSDT")] = _quote("LEGACYUSDT", "binance", "100", "100")

        svc = BotQueryService(
            positions=_StubPositionRepo([pos_with_ref, pos_legacy]),
            settings=_settings(),
            gateways={Exchange("aster"): aster_gw, Exchange("binance"): binance_gw},
        )
        out = await svc.positions_detail()
        # ABCUSDT block: long fill 100.5 vs ref 100 -> long PAID more, PnL
        # impact -0.500% on the long leg.
        assert "Entry slip: long -0.500% / short -0.500% ($-10.00)" in out
        # Legacy position shows n/a -- the line is rendered but doesn't
        # fabricate numbers.
        assert "LEGACYUSDT" in out
        assert "Entry slip: n/a" in out


class TestStatusSummaryTimeout:
    @pytest.mark.asyncio
    async def test_global_timeout_falls_back_to_funding_only(self, monkeypatch):
        # If the parallel quote fetch exceeds budget, we degrade to "no basis"
        # rather than blocking the Telegram command.
        from bot.application.services import bot_query

        monkeypatch.setattr(bot_query, "_QUOTE_FETCH_TIMEOUT_SEC", 0.001)

        pos = _make_position(
            symbol="ABCUSDT",
            long_exch="aster",
            short_exch="binance",
            long_entry="100",
            short_entry="100",
            funding="5.00",
            fees="1.00",
        )

        class _SlowGateway:
            def __init__(self, name: Exchange) -> None:
                self.exchange_name = name

            @property
            def exchange(self) -> Exchange:
                return self.exchange_name

            async def get_quote(self, symbol: Symbol) -> MarketQuote:
                await asyncio.sleep(1.0)  # exceed timeout
                return _quote(str(symbol), str(self.exchange_name), "100", "100")

        svc = BotQueryService(
            positions=_StubPositionRepo([pos]),
            settings=_settings(),
            gateways={
                Exchange("aster"): _SlowGateway(Exchange("aster")),  # type: ignore[arg-type]
                Exchange("binance"): _SlowGateway(Exchange("binance")),  # type: ignore[arg-type]
            },
        )
        out = await svc.status_summary(
            started_at=datetime.now(UTC),
            total_opened=1,
            total_closed=0,
            consecutive_errors=0,
        )
        # Timeout path -> n/a everywhere related to basis; net = fund - fees.
        assert "Basis: n/a" in out
        assert "NET: $+4.00" in out
