from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRequest,
    OrderSnapshot,
    OrderStatus,
    OrderType,
)
from bot.domain.services.config import FeeSchedule
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import FeeRate
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.dry_run_gateway import DryRunExchangeGateway


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


class _FixedQuoteSource:
    def __init__(self, bid: str, ask: str) -> None:
        self._bid = Price(Decimal(bid))
        self._ask = Price(Decimal(ask))

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        return MarketQuote(
            symbol=symbol,
            exchange=Exchange("aster"),
            bid=self._bid,
            ask=self._ask,
            bid_quantity=Quantity(Decimal("10")),
            ask_quantity=Quantity(Decimal("10")),
            timestamp=ANCHOR,
        )


class _FixedFeeProvider:
    def get_fees(self, exchange: Exchange) -> FeeSchedule:
        return FeeSchedule(
            maker=FeeRate.from_fraction("0.0002"),
            taker=FeeRate.from_fraction("0.0005"),
        )


def _make_gw() -> DryRunExchangeGateway:
    return DryRunExchangeGateway(
        exchange_name=Exchange("aster"),
        quote_source=_FixedQuoteSource(bid="60000", ask="60001"),
        fee_provider=_FixedFeeProvider(),
    )


def _req(*, side: Side = Side.LONG, client_order_id: str | None = None) -> OrderRequest:
    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("aster"),
        side=side,
        quantity=Quantity(Decimal("0.1")),
        order_type=OrderType.MARKET,
        client_order_id=client_order_id,
    )


# fetch_order


class TestFetchOrder:
    @pytest.mark.asyncio
    async def test_fetch_by_exchange_id_after_place_returns_filled(self) -> None:
        gw = _make_gw()
        result = await gw.place_order(_req())

        snap = await gw.fetch_order(
            symbol=Symbol("BTCUSDT"),
            exchange_order_id=result.exchange_order_id,
        )
        assert snap.status is OrderStatus.FILLED
        assert snap.exchange_order_id == result.exchange_order_id
        assert snap.fill_price == result.fill_price
        assert snap.filled_quantity == result.filled_quantity

    @pytest.mark.asyncio
    async def test_fetch_by_client_order_id_after_place_returns_filled(self) -> None:
        gw = _make_gw()
        await gw.place_order(_req(client_order_id="my-cli-1"))

        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="my-cli-1")
        assert snap.status is OrderStatus.FILLED
        assert snap.client_order_id == "my-cli-1"

    @pytest.mark.asyncio
    async def test_fetch_unknown_id_returns_not_found(self) -> None:
        gw = _make_gw()
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="ghost")
        assert snap.status is OrderStatus.NOT_FOUND
        assert snap.client_order_id == "ghost"
        assert snap.exchange_order_id is None
        assert snap.fill_price is None
        assert snap.filled_quantity.value == 0

    @pytest.mark.asyncio
    async def test_fetch_without_any_id_raises(self) -> None:
        gw = _make_gw()
        with pytest.raises(ValueError, match="requires either"):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"))


# cancel_order


class TestCancelOrder:
    @pytest.mark.asyncio
    async def test_cancel_filled_order_returns_filled_status(self) -> None:
        """Dry-run fills immediately, so cancel echoes the terminal state."""
        gw = _make_gw()
        result = await gw.place_order(_req(client_order_id="c-1"))

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="c-1")
        assert snap.status is OrderStatus.FILLED
        assert snap.exchange_order_id == result.exchange_order_id

    @pytest.mark.asyncio
    async def test_cancel_unknown_id_returns_not_found(self) -> None:
        gw = _make_gw()
        snap = await gw.cancel_order(
            symbol=Symbol("BTCUSDT"),
            client_order_id="never-placed",
        )
        assert snap.status is OrderStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_cancel_without_any_id_raises(self) -> None:
        gw = _make_gw()
        with pytest.raises(ValueError):
            await gw.cancel_order(symbol=Symbol("BTCUSDT"))


# fetch_positions


class TestFetchPositions:
    @pytest.mark.asyncio
    async def test_default_returns_empty_list(self) -> None:
        gw = _make_gw()
        positions = await gw.fetch_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_returns_simulated_positions(self) -> None:
        gw = _make_gw()
        pos = ExchangePosition(
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            quantity=Quantity(Decimal("0.1")),
            entry_price=Price(Decimal("60000")),
            mark_price=Price(Decimal("60100")),
            unrealized_pnl=Money(Decimal("10")),
            leverage=Decimal("3"),
            observed_at=ANCHOR,
        )
        gw.set_simulated_positions([pos])

        positions = await gw.fetch_positions()
        assert len(positions) == 1
        assert positions[0] == pos
        # Defensive copy: mutating returned list does not mutate internal.
        positions.append(pos)
        assert len(await gw.fetch_positions()) == 1


# fetch_balance


class TestFetchBalance:
    @pytest.mark.asyncio
    async def test_default_balance_has_large_free_margin(self) -> None:
        gw = _make_gw()
        bal = await gw.fetch_balance()
        assert bal.exchange == Exchange("aster")
        assert bal.total_equity.amount > 0
        assert bal.used_margin.amount == 0
        assert bal.free_margin == bal.total_equity

    @pytest.mark.asyncio
    async def test_set_simulated_balance_is_returned(self) -> None:
        gw = _make_gw()
        custom = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("2500")),
            used_margin=Money(Decimal("1000")),
            free_margin=Money(Decimal("1500")),
            timestamp=ANCHOR,
        )
        gw.set_simulated_balance(custom)
        assert await gw.fetch_balance() == custom

    @pytest.mark.asyncio
    async def test_reset_to_default(self) -> None:
        gw = _make_gw()
        custom = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("10")),
            used_margin=Money.zero(),
            free_margin=Money(Decimal("10")),
            timestamp=ANCHOR,
        )
        gw.set_simulated_balance(custom)
        gw.set_simulated_balance(None)
        bal = await gw.fetch_balance()
        assert bal.total_equity.amount > Decimal("10")


# simulate_external_order


class TestSimulateExternalOrder:
    @pytest.mark.asyncio
    async def test_injected_snapshot_is_fetchable(self) -> None:
        gw = _make_gw()
        snap = OrderSnapshot(
            client_order_id="external-1",
            exchange_order_id="ex-ext-1",
            exchange=Exchange("aster"),
            symbol=Symbol("ETHUSDT"),
            status=OrderStatus.OPEN,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            filled_at=None,
            observed_at=ANCHOR,
        )
        gw.simulate_external_order(snap)

        by_client = await gw.fetch_order(symbol=Symbol("ETHUSDT"), client_order_id="external-1")
        by_exchange = await gw.fetch_order(symbol=Symbol("ETHUSDT"), exchange_order_id="ex-ext-1")
        assert by_client.status is OrderStatus.OPEN
        assert by_exchange.status is OrderStatus.OPEN


# DTO properties


class TestOrderSnapshotProperties:
    def _base(self, status: OrderStatus) -> OrderSnapshot:
        return OrderSnapshot(
            client_order_id="c",
            exchange_order_id="e",
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            status=status,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            filled_at=None,
            observed_at=ANCHOR,
        )

    @pytest.mark.parametrize(
        "status, is_terminal, is_filled, is_open",
        [
            (OrderStatus.FILLED, True, True, False),
            (OrderStatus.PARTIALLY_FILLED, False, False, True),
            (OrderStatus.OPEN, False, False, True),
            (OrderStatus.CANCELLED, True, False, False),
            (OrderStatus.REJECTED, True, False, False),
            (OrderStatus.NOT_FOUND, True, False, False),
            (OrderStatus.FAILED, True, False, False),
        ],
    )
    def test_status_classification(self, status, is_terminal, is_filled, is_open) -> None:
        snap = self._base(status)
        assert snap.is_terminal is is_terminal
        assert snap.is_filled is is_filled
        assert snap.is_open is is_open


class TestBalanceRatios:
    def test_margin_ratio_empty(self) -> None:
        bal = Balance(
            exchange=Exchange("aster"),
            total_equity=Money.zero(),
            used_margin=Money.zero(),
            free_margin=Money.zero(),
            timestamp=ANCHOR,
        )
        assert bal.margin_ratio == Decimal(0)
        assert bal.free_ratio == Decimal(0)

    def test_margin_ratio_partial(self) -> None:
        bal = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("1000")),
            used_margin=Money(Decimal("300")),
            free_margin=Money(Decimal("700")),
            timestamp=ANCHOR,
        )
        assert bal.margin_ratio == Decimal("0.3")
        assert bal.free_ratio == Decimal("0.7")


class TestExchangePositionSide:
    def test_positive_quantity_is_long(self) -> None:
        pos = ExchangePosition(
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            quantity=Quantity(Decimal("0.1")),
            entry_price=Price(Decimal("60000")),
            mark_price=None,
            unrealized_pnl=Money.zero(),
            leverage=Decimal("3"),
            observed_at=ANCHOR,
        )
        assert pos.side is Side.LONG
        assert pos.is_flat is False

    def test_negative_quantity_is_short(self) -> None:
        pos = ExchangePosition(
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            quantity=Quantity(Decimal("-0.1")),
            entry_price=Price(Decimal("60000")),
            mark_price=None,
            unrealized_pnl=Money.zero(),
            leverage=Decimal("3"),
            observed_at=ANCHOR,
        )
        assert pos.side is Side.SHORT
        assert pos.is_flat is False

    def test_zero_quantity_is_flat(self) -> None:
        pos = ExchangePosition(
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            quantity=Quantity(Decimal(0)),
            entry_price=Price(Decimal("60000")),
            mark_price=None,
            unrealized_pnl=Money.zero(),
            leverage=Decimal("3"),
            observed_at=ANCHOR,
        )
        assert pos.is_flat is True


class TestOrderRequestClientOrderId:
    def test_default_is_none(self) -> None:
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            order_type=OrderType.MARKET,
        )
        assert req.client_order_id is None

    def test_accepts_explicit_value(self) -> None:
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            order_type=OrderType.MARKET,
            client_order_id="my-uuid-1",
        )
        assert req.client_order_id == "my-uuid-1"


def _ioc(*, side: Side, limit: str) -> OrderRequest:
    from bot.application.dto.order import OrderTimeInForce

    return OrderRequest(
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("aster"),
        side=side,
        quantity=Quantity(Decimal("0.1")),
        order_type=OrderType.LIMIT,
        limit_price=Price(Decimal(limit)),
        client_order_id="ioc-1",
        time_in_force=OrderTimeInForce.IOC,
    )


class TestImmediateLimitSimulation:
    """bid 60000 / ask 60001: an IOC fills at the touch when the touch is inside the limit, and is
    cancelled unfilled when it is not.
    """

    @pytest.mark.asyncio
    async def test_buy_inside_the_cap_fills_at_the_ask(self) -> None:
        gw = _make_gw()
        result = await gw.place_order(_ioc(side=Side.LONG, limit="60010"))
        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("60001"))
        assert result.filled_quantity.value == Decimal("0.1")

    @pytest.mark.asyncio
    async def test_buy_below_the_ask_is_cancelled_unfilled(self) -> None:
        gw = _make_gw()
        result = await gw.place_order(_ioc(side=Side.LONG, limit="60000.5"))
        assert result.status is OrderStatus.CANCELLED
        assert result.filled_quantity.value == 0
        assert result.fill_price is None
        assert result.reject_detail is not None and "ioc_unfilled" in result.reject_detail
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="ioc-1")
        assert snap.status is OrderStatus.CANCELLED
        assert snap.reason is not None and "ioc_unfilled" in snap.reason

    @pytest.mark.asyncio
    async def test_sell_inside_the_cap_fills_at_the_bid(self) -> None:
        gw = _make_gw()
        result = await gw.place_order(_ioc(side=Side.SHORT, limit="59990"))
        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("60000"))

    @pytest.mark.asyncio
    async def test_sell_above_the_bid_is_cancelled_unfilled(self) -> None:
        gw = _make_gw()
        result = await gw.place_order(_ioc(side=Side.SHORT, limit="60000.5"))
        assert result.status is OrderStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_resting_limit_still_fills_at_its_price(self) -> None:
        gw = _make_gw()
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("59000")),
        )
        result = await gw.place_order(req)
        assert result.status is OrderStatus.FILLED
        assert result.fill_price == Price(Decimal("59000"))


# simulated capital


class _Books:
    """Stand-in for SimulatedVenueCapital: dry_run keeping per-venue books."""

    def __init__(self, free: str) -> None:
        self.asked_for: list[Exchange] = []
        self._free = Decimal(free)

    async def balance(self, exchange: Exchange, *, at: datetime) -> Balance:
        self.asked_for.append(exchange)
        return Balance(
            exchange=exchange,
            total_equity=Money(self._free),
            used_margin=Money(Decimal(0)),
            free_margin=Money(self._free),
            timestamp=at,
        )


class TestSimulatedCapital:
    @pytest.mark.asyncio
    async def test_books_replace_the_fake_hundred_thousand(self) -> None:
        books = _Books(free="360")
        gw = DryRunExchangeGateway(
            exchange_name=Exchange("aster"),
            quote_source=_FixedQuoteSource(bid="60000", ask="60001"),
            fee_provider=_FixedFeeProvider(),
            capital=books,
        )

        bal = await gw.fetch_balance()

        assert bal.free_margin.amount == Decimal("360")
        assert books.asked_for == [Exchange("aster")]

    @pytest.mark.asyncio
    async def test_an_explicit_simulated_balance_still_wins(self) -> None:
        """The margin-monitor tests set a balance directly; books must not override what a test pinned."""
        books = _Books(free="360")
        gw = DryRunExchangeGateway(
            exchange_name=Exchange("aster"),
            quote_source=_FixedQuoteSource(bid="60000", ask="60001"),
            fee_provider=_FixedFeeProvider(),
            capital=books,
        )
        pinned = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("99")),
            used_margin=Money(Decimal("0")),
            free_margin=Money(Decimal("99")),
            timestamp=ANCHOR,
        )
        gw.set_simulated_balance(pinned)

        assert (await gw.fetch_balance()) is pinned
        assert books.asked_for == []


class TestSimulatedFunding:
    @pytest.mark.asyncio
    async def test_a_symbol_the_simulator_has_not_reached_is_unreadable(self) -> None:
        from bot.infrastructure.exchanges.dry_run_gateway import FundingNotSimulatedError

        gw = _make_gw()

        with pytest.raises(FundingNotSimulatedError, match="ONGUSDT"):
            await gw.get_funding_payment_since(symbol=Symbol("ONGUSDT"), since_exchange_order_id="")

    @pytest.mark.asyncio
    async def test_a_computed_zero_is_still_zero(self) -> None:
        """The other half of the discipline: once the simulator has computed it, zero is an answer, not
        an absence.
        """
        gw = _make_gw()
        gw.set_simulated_funding(Symbol("ONGUSDT"), Money(Decimal(0)))

        assert await gw.get_funding_payment_since(symbol=Symbol("ONGUSDT"), since_exchange_order_id="") == Money(
            Decimal(0)
        )

    @pytest.mark.asyncio
    async def test_what_the_simulator_computed_is_what_the_accrual_reads(self) -> None:
        gw = _make_gw()
        gw.set_simulated_funding(Symbol("ONGUSDT"), Money(Decimal("5.5227")))

        got = await gw.get_funding_payment_since(symbol=Symbol("ONGUSDT"), since_exchange_order_id="")

        assert got == Money(Decimal("5.5227"))
