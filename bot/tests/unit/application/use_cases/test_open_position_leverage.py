"""Tests for OpenPositionUseCase pre-flight set_leverage (v6)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.application.dto.market_quote import MarketQuote
from bot.application.use_cases.open_position import (
    OpenPositionUseCase,
    OpenRequest,
    Rejected,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.services.entry_validator import EntryDecision, RejectionReason
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.null_symbols_filters import (
    NullSymbolFiltersProvider,
)
from bot.tests.unit.application._fakes.ports import FakeExchangeGateway


# Test fixtures (compact; not meant to exercise full open flow)


def _make_quote(symbol: Symbol) -> MarketQuote:
    now = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)
    return MarketQuote(
        exchange=Exchange("binance"),  # filled per-gw at lookup time
        symbol=symbol,
        bid=Price.of("100"),
        ask=Price.of("100.1"),
        bid_quantity=Quantity(Decimal("1")),
        ask_quantity=Quantity(Decimal("1")),
        timestamp=now,
    )


def _make_opportunity() -> ScoredOpportunity:
    """Minimal stub."""
    opp = MagicMock(spec=ScoredOpportunity)
    opp.symbol = Symbol("BTCUSDT")
    opp.pair = MagicMock()
    opp.pair.long_exchange = Exchange("binance")
    opp.pair.short_exchange = Exchange("aster")
    opp.pair.symbol = Symbol("BTCUSDT")
    return opp


@pytest.fixture
def gateways() -> Mapping[Exchange, FakeExchangeGateway]:
    binance_gw = FakeExchangeGateway(exchange_name=Exchange("binance"))
    aster_gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
    binance_gw.quotes[Symbol("BTCUSDT")] = _make_quote(Symbol("BTCUSDT"))
    aster_gw.quotes[Symbol("BTCUSDT")] = _make_quote(Symbol("BTCUSDT"))
    return {
        Exchange("binance"): binance_gw,
        Exchange("aster"): aster_gw,
    }


def _make_use_case(
    gateways: Mapping[Exchange, FakeExchangeGateway],
    *,
    target_leverage: int = 5,
    margin_mode: str = "cross",
) -> OpenPositionUseCase:
    """Construct a use case with mocked downstream collaborators."""
    validator = MagicMock()
    validator.validate.return_value = EntryDecision.accept()

    positions = MagicMock()
    positions.list_open = AsyncMock(return_value=[])
    positions.has_open_with_symbol = AsyncMock(return_value=False)

    fee_provider = MagicMock()
    # FeeProvider Protocol: get_fees(exchange) -> FeeSchedule with .taker.fraction.
    fee_schedule = MagicMock()
    fee_schedule.taker.fraction = Decimal("0.0005")
    fee_provider.get_fees.return_value = fee_schedule

    event_bus = AsyncMock()
    notifier = AsyncMock()
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)

    return OpenPositionUseCase(
        uow_factory=lambda: AsyncMock(),
        gateways=gateways,
        event_bus=event_bus,
        notifier=notifier,
        clock=clock,
        validator=validator,
        fee_provider=fee_provider,
        positions=positions,
        max_positions=10,
        symbol_filters=NullSymbolFiltersProvider(),
        target_leverage=target_leverage,
        margin_mode=margin_mode,
    )


def _make_request() -> OpenRequest:
    return OpenRequest(
        opportunity=_make_opportunity(),
        quantity=Quantity(Decimal("1")),
        live_entry_basis=SlippagePct.from_percent("-0.5"),
        live_spread_hourly=Decimal("0.0001"),
        min_live_spread_hourly=Decimal("0"),
    )


# Tests


class TestSetupLeverageHelper:
    """Direct tests of _setup_leverage by construction."""

    @pytest.mark.asyncio
    async def test_both_gateways_called_long_first(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        uc = _make_use_case(gateways, target_leverage=5, margin_mode="cross")
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]

        result = await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert result == (Decimal(5), Decimal(5))  # success -> accepted (long, short) leverages
        assert long_gw.set_leverage_calls == [("BTCUSDT", 5, "cross")]
        assert short_gw.set_leverage_calls == [("BTCUSDT", 5, "cross")]

    @pytest.mark.asyncio
    async def test_long_failure_short_not_called(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        uc = _make_use_case(gateways)
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]
        long_gw.simulated_leverage_caps[Symbol("BTCUSDT")] = 0  # -> reject

        result = await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.LEVERAGE_SETUP_FAILED
        assert "binance" in result.reason.lower()
        # Critical: we never reached the short leg.
        assert long_gw.set_leverage_calls == [("BTCUSDT", 5, "cross")]
        assert short_gw.set_leverage_calls == []

    @pytest.mark.asyncio
    async def test_short_failure_long_already_called(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        """Long leg's set_leverage already happened - it was idempotent."""
        uc = _make_use_case(gateways)
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]
        short_gw.simulated_leverage_caps[Symbol("BTCUSDT")] = 0

        result = await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.LEVERAGE_SETUP_FAILED
        assert "aster" in result.reason.lower()
        assert long_gw.set_leverage_calls == [("BTCUSDT", 5, "cross")]
        assert short_gw.set_leverage_calls == [("BTCUSDT", 5, "cross")]

    @pytest.mark.asyncio
    async def test_capped_is_non_fatal(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        """Exchange caps below requested -> proceed with warning."""
        uc = _make_use_case(gateways, target_leverage=10)
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]
        # Binance caps at 5x for this symbol.
        long_gw.simulated_leverage_caps[Symbol("BTCUSDT")] = 5

        result = await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert result == (Decimal(5), Decimal(10))  # capped long accepted 5, short 10
        assert long_gw.set_leverage_calls == [("BTCUSDT", 10, "cross")]
        assert short_gw.set_leverage_calls == [("BTCUSDT", 10, "cross")]

    @pytest.mark.asyncio
    async def test_transport_error_rejects(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        uc = _make_use_case(gateways)
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]
        long_gw.next_set_leverage_exceptions.append(ConnectionError("dns"))

        result = await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.LEVERAGE_SETUP_FAILED
        assert "transport" in result.reason.lower() or "ConnectionError" in str(result.reason)
        assert short_gw.set_leverage_calls == []

    @pytest.mark.asyncio
    async def test_margin_mode_threaded_through(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        uc = _make_use_case(gateways, target_leverage=3, margin_mode="isolated")
        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]

        await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert long_gw.set_leverage_calls == [("BTCUSDT", 3, "isolated")]
        assert short_gw.set_leverage_calls == [("BTCUSDT", 3, "isolated")]

    @pytest.mark.asyncio
    async def test_target_leverage_default_is_one(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        """Tests that don't pass target_leverage get 1x - a safe value every exchange accepts."""
        validator = MagicMock()
        validator.validate.return_value = EntryDecision.accept()
        positions = MagicMock()
        positions.list_open = AsyncMock(return_value=[])
        positions.has_open_with_symbol = AsyncMock(return_value=False)
        fee_provider = MagicMock()
        fee_schedule = MagicMock()
        fee_schedule.taker.fraction = Decimal("0.0005")
        fee_provider.get_fees.return_value = fee_schedule
        event_bus = AsyncMock()
        notifier = AsyncMock()
        clock = MagicMock()
        clock.now.return_value = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)

        uc = OpenPositionUseCase(
            uow_factory=lambda: AsyncMock(),
            gateways=gateways,
            event_bus=event_bus,
            notifier=notifier,
            clock=clock,
            validator=validator,
            fee_provider=fee_provider,
            positions=positions,
            max_positions=10,
            symbol_filters=NullSymbolFiltersProvider(),
        )

        long_gw = gateways[Exchange("binance")]
        short_gw = gateways[Exchange("aster")]

        await uc._setup_leverage(
            long_gw=long_gw,
            short_gw=short_gw,
            symbol=Symbol("BTCUSDT"),
        )

        assert long_gw.set_leverage_calls == [("BTCUSDT", 1, "cross")]
        assert short_gw.set_leverage_calls == [("BTCUSDT", 1, "cross")]

    def test_invalid_target_leverage_raises_at_init(self, gateways: Mapping[Exchange, FakeExchangeGateway]) -> None:
        with pytest.raises(ValueError, match="target_leverage"):
            _make_use_case(gateways, target_leverage=0)
