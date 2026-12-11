from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFundingLedger,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position():
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            price=Price.of("60000"),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.1")),
            price=Price.of("60010"),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=ANCHOR,
    )
    pos.pull_events()
    return pos


def _build_uc(positions, gateways, ledger):
    return AccrueFundingUseCase(
        uow_factory=make_uow_factory(positions, FakeTradeRepository()),
        positions=positions,
        gateways=gateways,
        ledger=ledger,
        event_bus=FakeEventBus(),
        clock=FakeClock(current=ANCHOR + timedelta(hours=8)),
    )


class TestAccrue:
    @pytest.mark.asyncio
    async def test_first_accrual_records_delta(self):
        positions = FakePositionRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        gateways[Exchange("aster")].funding_payments[Symbol("BTCUSDT")] = Money.usd("-0.5")
        gateways[Exchange("binance")].funding_payments[Symbol("BTCUSDT")] = Money.usd("2.5")

        ledger = FakeFundingLedger()
        uc = _build_uc(positions, gateways, ledger)

        result = await uc.execute()
        assert result.accrued_count == 1  # one position touched
        # Net funding recorded on the aggregate: 2.5 - 0.5 = 2.0
        stored = await positions.get(pos.id)
        assert stored.funding_received.amount == Decimal("2.0")
        # Ledger now reflects what we recorded
        assert (await ledger.get_recorded(position_id=pos.id, exchange=Exchange("aster"))).amount == Decimal("-0.5")
        assert (await ledger.get_recorded(position_id=pos.id, exchange=Exchange("binance"))).amount == Decimal("2.5")

    @pytest.mark.asyncio
    async def test_second_accrual_records_only_delta(self):
        positions = FakePositionRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        gateways[Exchange("binance")].funding_payments[Symbol("BTCUSDT")] = Money.usd("2.0")

        ledger = FakeFundingLedger()
        # Prior state: we already recorded 1.5 on binance
        await ledger.set_recorded(
            position_id=pos.id,
            exchange=Exchange("binance"),
            amount=Money.usd("1.5"),
        )
        uc = _build_uc(positions, gateways, ledger)

        await uc.execute()
        # Delta: 2.0 - 1.5 = 0.5 applied to aggregate
        stored = await positions.get(pos.id)
        assert stored.funding_received.amount == Decimal("0.5")

    @pytest.mark.asyncio
    async def test_no_new_funding_nothing_accrued(self):
        positions = FakePositionRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        # No funding_payments configured -> gateway returns zero
        ledger = FakeFundingLedger()
        uc = _build_uc(positions, gateways, ledger)

        result = await uc.execute()
        assert result.accrued_count == 0
        stored = await positions.get(pos.id)
        assert stored.funding_received.amount == Decimal(0)

    @pytest.mark.asyncio
    async def test_no_open_positions_noop(self):
        positions = FakePositionRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        ledger = FakeFundingLedger()
        uc = _build_uc(positions, gateways, ledger)

        result = await uc.execute()
        assert result.accrued_count == 0
        assert result.skipped == 0


class TestUnreadableLeg:
    """A leg we cannot READ must not erase a leg we can."""

    @staticmethod
    async def _setup(*, failing: str):
        positions = FakePositionRepository()
        pos = _open_position()
        await positions.save(pos)
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        gateways[Exchange("aster")].funding_payments[Symbol("BTCUSDT")] = Money.usd("0.81")
        gateways[Exchange("binance")].funding_payments[Symbol("BTCUSDT")] = Money.usd("-2.69")

        async def _boom(**_kwargs):
            raise NotSupportedError("venue serves no funding history")

        gateways[Exchange(failing)].get_funding_payment_since = _boom
        return positions, pos, gateways, FakeFundingLedger()

    @pytest.mark.asyncio
    async def test_the_readable_leg_is_still_recorded(self):
        positions, pos, gateways, ledger = await self._setup(failing="binance")

        result = await _build_uc(positions, gateways, ledger).execute()

        assert ledger._data[(pos.id, Exchange("aster"))] == Money.usd("0.81")
        assert (pos.id, Exchange("binance")) not in ledger._data
        assert result.accrued_count == 1

    @pytest.mark.asyncio
    async def test_either_leg_may_be_the_unreadable_one(self):
        positions, pos, gateways, ledger = await self._setup(failing="aster")

        await _build_uc(positions, gateways, ledger).execute()

        assert ledger._data[(pos.id, Exchange("binance"))] == Money.usd("-2.69")
        assert (pos.id, Exchange("aster")) not in ledger._data

    @pytest.mark.asyncio
    async def test_both_unreadable_records_nothing_and_does_not_raise(self):
        positions, _pos, gateways, ledger = await self._setup(failing="aster")

        async def _boom(**_kwargs):
            raise NotSupportedError("venue serves no funding history")

        gateways[Exchange("binance")].get_funding_payment_since = _boom

        result = await _build_uc(positions, gateways, ledger).execute()

        assert ledger._data == {}
        assert result.accrued_count == 0


class NotSupportedError(Exception):
    """Stand-in for ccxt's NotSupported, which the bot must not import here."""
