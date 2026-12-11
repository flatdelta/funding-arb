"""OpenPositionUseCase with price-capped IOC entry legs."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderTimeInForce,
    OrderType,
)
from bot.application.use_cases.open_position import (
    ENTRY_PRICE_CAP_NO_QUOTE,
    ENTRY_PRICE_CAP_PARTIAL,
    ENTRY_PRICE_CAP_UNFILLED,
    HalfOpen,
    Opened,
    OpenPositionUseCase,
    OpenRequest,
    OpenUnknown,
    Rejected,
    _filled_qty,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.order_types import LegRole, OrderState
from bot.domain.entities.position_types import PositionState
from bot.domain.services.config import FilterConfig
from bot.domain.services.entry_validator import EntryValidator, RejectionReason
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters
from bot.infrastructure.market_data.in_memory_symbol_filters import InMemorySymbolFiltersProvider
from bot.infrastructure.market_data.null_symbols_filters import NullSymbolFiltersProvider
from bot.tests.unit.application._fakes.builders import quote
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeNotifier,
    FakeOrderRepository,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)
from bot.tests.unit.domain.entities._builders import make_pair_stats


ANCHOR = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)
SYMBOL = Symbol("BTCUSDT")
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
CAPS = {ASTER: Decimal("60"), BINANCE: Decimal("25")}


def _make_opportunity() -> ScoredOpportunity:
    stats = make_pair_stats(symbol=SYMBOL.value, stability_3d="0.9", avg_apr_3d="3.0")
    return ScoredOpportunity(
        stats=stats,
        score=Ratio.from_fraction("0.8"),
        persistence_score=Ratio.from_fraction("0.9"),
        breakeven_score=Ratio.from_fraction("0.7"),
        magnitude_score=Ratio.from_fraction("0.6"),
        streak_score=Ratio.from_fraction("0.5"),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(12),
        expected_daily_funding=Money.usd("1"),
    )


def _validator() -> EntryValidator:
    return EntryValidator(
        filter_config=FilterConfig(
            min_rate_history_hours=Decimal(24),
            min_avg_spread_3d_apr=AnnualRate.from_fraction("1.0"),
            min_rate_stability_3d=Ratio.from_fraction("0.5"),
            max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
        ),
        min_score=Ratio.from_fraction("0.5"),
        min_liquidity=Ratio.from_fraction("0.5"),
        live_basis_slippage_tolerance=SlippagePct.from_percent("0.5"),
    )


def _gateways(*, long_mid: str = "60000", short_mid: str = "60000") -> dict[Exchange, FakeExchangeGateway]:
    long_gw = FakeExchangeGateway(exchange_name=ASTER)
    short_gw = FakeExchangeGateway(exchange_name=BINANCE)
    # 0.01% spread -> bid/ask 3 bps either side of mid.
    long_gw.quotes[SYMBOL] = quote(symbol=SYMBOL, exchange=ASTER, mid_price=long_mid, anchor=ANCHOR)
    short_gw.quotes[SYMBOL] = quote(symbol=SYMBOL, exchange=BINANCE, mid_price=short_mid, anchor=ANCHOR)
    return {ASTER: long_gw, BINANCE: short_gw}


def _filters(
    *,
    long_step: str = "0",
    long_min: str = "0",
    short_step: str = "0",
    short_min: str = "0",
) -> InMemorySymbolFiltersProvider:
    provider = InMemorySymbolFiltersProvider()
    provider.register(ASTER, SYMBOL, SymbolFilters(min_qty=Decimal(long_min), step_size=Decimal(long_step)))
    provider.register(BINANCE, SYMBOL, SymbolFilters(min_qty=Decimal(short_min), step_size=Decimal(short_step)))
    return provider


def _build_uc(
    *,
    gateways: dict[Exchange, FakeExchangeGateway],
    caps: dict[Exchange, Decimal] | None = CAPS,
    symbol_filters=None,
):
    positions = FakePositionRepository()
    orders = FakeOrderRepository()
    notifier = FakeNotifier()
    uc = OpenPositionUseCase(
        uow_factory=make_uow_factory(positions, FakeTradeRepository(), orders),
        gateways=gateways,
        event_bus=FakeEventBus(),
        notifier=notifier,
        clock=FakeClock(current=ANCHOR),
        validator=_validator(),
        fee_provider=FakeFeeProvider(),
        positions=positions,
        max_positions=10,
        symbol_filters=symbol_filters or NullSymbolFiltersProvider(),
        entry_price_caps=caps,
    )
    return uc, positions, orders, notifier


def _request(qty: str = "0.1") -> OpenRequest:
    return OpenRequest(
        opportunity=_make_opportunity(),
        quantity=Quantity(Decimal(qty)),
        live_entry_basis=SlippagePct.from_percent("0.1"),
        live_spread_hourly=Decimal("0.001"),
        min_live_spread_hourly=Decimal("0.0001"),
    )


def _result(
    status: OrderStatus,
    *,
    filled: str = "0",
    price: str | None = "60000",
    detail: str | None = None,
) -> OrderResult:
    filled_dec = Decimal(filled)
    return OrderResult(
        request=None,  # type: ignore[arg-type]
        status=status,
        fill_price=Price(Decimal(price)) if price is not None and filled_dec > 0 else None,
        filled_quantity=Quantity(filled_dec),
        fees_paid=Money.zero(),
        exchange_order_id="ex-1",
        filled_at=ANCHOR if filled_dec > 0 else None,
        reject_detail=detail,
    )


def _by_role(orders: FakeOrderRepository) -> dict[LegRole, list]:
    out: dict[LegRole, list] = {}
    for o in orders._by_id.values():
        out.setdefault(o.leg_role, []).append(o)
    return out


# Pricing


class TestCappedLegPricing:
    @pytest.mark.asyncio
    async def test_legs_are_ioc_limits_capped_off_the_fresh_mid(self) -> None:
        gws = _gateways(long_mid="60000", short_mid="60100")
        uc, positions, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Opened)
        long_req = gws[ASTER].placed[0]
        short_req = gws[BINANCE].placed[0]
        assert long_req.order_type is OrderType.LIMIT
        assert long_req.time_in_force is OrderTimeInForce.IOC
        assert long_req.is_immediate
        # aster cap 60 bps above its mid; binance 25 bps below its mid.
        assert long_req.limit_price == Price(Decimal("60000") * Decimal("1.0060"))
        assert short_req.limit_price == Price(Decimal("60100") * Decimal("0.9975"))
        assert long_req.reduce_only is False and short_req.reduce_only is False
        by_role = _by_role(orders)
        assert by_role[LegRole.OPEN_LONG][0].order_type == "limit"
        assert by_role[LegRole.OPEN_LONG][0].limit_price == long_req.limit_price
        assert by_role[LegRole.OPEN_SHORT][0].limit_price == short_req.limit_price
        assert len(await positions.list_open()) == 1

    @pytest.mark.asyncio
    async def test_no_caps_keeps_naked_market_legs(self) -> None:
        gws = _gateways()
        uc, _, orders, _ = _build_uc(gateways=gws, caps=None)

        decision = await uc.execute(_request())

        assert isinstance(decision, Opened)
        assert all(r.order_type is OrderType.MARKET for r in gws[ASTER].placed + gws[BINANCE].placed)
        assert _by_role(orders)[LegRole.OPEN_LONG][0].order_type == "market"

    @pytest.mark.asyncio
    async def test_venue_without_a_cap_is_refused_not_crossed_blind(self) -> None:
        gws = _gateways()
        uc, _, _, _ = _build_uc(gateways=gws, caps={BINANCE: Decimal("25")})

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.EXCHANGE_UNAVAILABLE
        assert decision.reason.startswith(ENTRY_PRICE_CAP_NO_QUOTE)
        assert gws[ASTER].placed == [] and gws[BINANCE].placed == []

    @pytest.mark.asyncio
    async def test_unquotable_long_venue_refuses_before_any_order(self) -> None:
        gws = _gateways()
        del gws[ASTER].quotes[SYMBOL]  # get_quote raises
        uc, _, _, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.EXCHANGE_UNAVAILABLE
        assert decision.reason.startswith(ENTRY_PRICE_CAP_NO_QUOTE)
        assert gws[ASTER].placed == []

    @pytest.mark.asyncio
    async def test_unquotable_short_venue_unwinds_the_long(self) -> None:
        """The long is filled when the short venue cannot be quoted."""
        gws = _gateways()
        del gws[BINANCE].quotes[SYMBOL]
        uc, _, orders, notifier = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.LEG_OPEN_REJECTED
        assert decision.failed_exchanges == ("binance",)
        assert ENTRY_PRICE_CAP_NO_QUOTE in decision.reason and "rolled back" in decision.reason
        assert gws[BINANCE].placed == []
        rollback = gws[ASTER].placed[1]
        assert rollback.order_type is OrderType.MARKET and rollback.reduce_only and rollback.side is Side.SHORT
        assert _by_role(orders)[LegRole.ROLLBACK_LONG][0].state is OrderState.FILLED
        assert ENTRY_PRICE_CAP_NO_QUOTE in notifier.sent[0][1]


# Nothing filled


class TestCapUnfilled:
    @pytest.mark.asyncio
    async def test_long_ioc_cancelled_unfilled_is_a_coded_refusal(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.CANCELLED, detail="ioc expired")]
        uc, positions, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.LEG_OPEN_REJECTED
        assert decision.failed_exchanges == ("aster",)
        assert decision.reason.startswith(ENTRY_PRICE_CAP_UNFILLED)
        assert "60 bps" in decision.reason and "mid 60000" in decision.reason
        assert gws[BINANCE].placed == []
        long_order = _by_role(orders)[LegRole.OPEN_LONG][0]
        assert long_order.state is OrderState.CANCELLED
        assert long_order.error_code == "cancelled_unfilled"
        assert long_order.error_message == "ioc expired"
        assert await positions.list_open() == []

    @pytest.mark.asyncio
    async def test_long_rejected_by_the_venue_keeps_the_venue_text(self) -> None:
        """A venue refusal is not a cap refusal: no cap code, the venue's own text survives into the
        journal detail.
        """
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.REJECTED, detail="-2019 margin insufficient")]
        uc, _, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert not decision.reason.startswith("entry_price_cap")
        assert "margin insufficient" in decision.reason
        assert _by_role(orders)[LegRole.OPEN_LONG][0].state is OrderState.REJECTED

    @pytest.mark.asyncio
    async def test_short_ioc_cancelled_unfilled_rolls_the_long_back_at_its_fill(self) -> None:
        gws = _gateways()
        gws[BINANCE].next_order_results = [_result(OrderStatus.CANCELLED)]
        uc, positions, orders, notifier = _build_uc(gateways=gws)

        decision = await uc.execute(_request())

        assert isinstance(decision, Rejected)
        assert decision.failed_exchanges == ("binance",)
        assert decision.reason.startswith(ENTRY_PRICE_CAP_UNFILLED)
        assert "short leg on binance" in decision.reason
        rollback = gws[ASTER].placed[1]
        assert rollback.quantity == Quantity(Decimal("0.1")) and rollback.reduce_only
        by_role = _by_role(orders)
        assert by_role[LegRole.OPEN_SHORT][0].state is OrderState.CANCELLED
        assert by_role[LegRole.ROLLBACK_LONG][0].state is OrderState.FILLED
        assert await positions.list_open() == []
        assert "No entry on BTCUSDT" in notifier.sent[0][1] and ENTRY_PRICE_CAP_UNFILLED in notifier.sent[0][1]


# Partial first leg


class TestPartialLong:
    @pytest.mark.asyncio
    async def test_short_is_sized_to_what_the_long_filled(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.06")]
        uc, positions, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        assert gws[BINANCE].placed[0].quantity == Quantity(Decimal("0.06"))
        assert len(gws[ASTER].placed) == 1  # nothing to trim
        pos = (await positions.list_open())[0]
        assert pos.long_leg.quantity == Quantity(Decimal("0.06"))
        assert pos.short_leg.quantity == Quantity(Decimal("-0.06"))
        assert _by_role(orders)[LegRole.OPEN_LONG][0].state is OrderState.PARTIAL

    @pytest.mark.asyncio
    async def test_filled_status_with_a_smaller_size_is_a_partial_too(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.FILLED, filled="0.07")]
        uc, positions, _, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        assert gws[BINANCE].placed[0].quantity == Quantity(Decimal("0.07"))
        assert (await positions.list_open())[0].long_leg.quantity == Quantity(Decimal("0.07"))

    @pytest.mark.asyncio
    async def test_short_lands_on_its_venues_lot_grid_and_the_gap_is_trimmed(self) -> None:
        """aster filled 0.06 on a 0.01 grid; binance trades in 0.05 steps."""
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.06")]
        uc, positions, orders, _ = _build_uc(
            gateways=gws, symbol_filters=_filters(long_step="0.01", short_step="0.05", short_min="0.05")
        )

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        assert gws[BINANCE].placed[0].quantity == Quantity(Decimal("0.05"))
        trim = gws[ASTER].placed[1]
        assert trim.order_type is OrderType.MARKET and trim.reduce_only and trim.side is Side.SHORT
        assert trim.quantity == Quantity(Decimal("0.01"))
        by_role = _by_role(orders)
        assert by_role[LegRole.ROLLBACK_LONG][0].quantity == Quantity(Decimal("0.01"))
        assert by_role[LegRole.ROLLBACK_LONG][0].state is OrderState.FILLED
        assert (await positions.list_open())[0].long_leg.quantity == Quantity(Decimal("0.05"))

    @pytest.mark.asyncio
    async def test_partial_below_the_short_minimum_is_unwound(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.03")]
        uc, positions, orders, notifier = _build_uc(
            gateways=gws, symbol_filters=_filters(long_step="0.01", short_step="0.01", short_min="0.05")
        )

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.LEG_OPEN_REJECTED
        assert decision.reason.startswith(ENTRY_PRICE_CAP_PARTIAL)
        assert decision.failed_exchanges == ("aster",)
        assert gws[BINANCE].placed == []
        rollback = gws[ASTER].placed[1]
        assert rollback.quantity == Quantity(Decimal("0.03")) and rollback.reduce_only
        assert _by_role(orders)[LegRole.ROLLBACK_LONG][0].state is OrderState.FILLED
        assert await positions.list_open() == []
        assert ENTRY_PRICE_CAP_PARTIAL in notifier.sent[0][1]


# Partial second leg


class TestPartialShort:
    @pytest.mark.asyncio
    async def test_long_excess_is_trimmed_and_position_recorded_at_the_hedge(self) -> None:
        gws = _gateways()
        gws[BINANCE].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.04")]
        uc, positions, orders, notifier = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        trim = gws[ASTER].placed[1]
        assert trim.quantity == Quantity(Decimal("0.06")) and trim.reduce_only
        pos = (await positions.list_open())[0]
        assert pos.long_leg.quantity == Quantity(Decimal("0.04"))
        assert pos.short_leg.quantity == Quantity(Decimal("-0.04"))
        by_role = _by_role(orders)
        assert by_role[LegRole.OPEN_SHORT][0].state is OrderState.PARTIAL
        assert by_role[LegRole.ROLLBACK_LONG][0].state is OrderState.FILLED
        assert notifier.sent == []

    @pytest.mark.asyncio
    async def test_excess_below_one_lot_step_is_dust_not_an_order(self) -> None:
        gws = _gateways()
        gws[BINANCE].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.05")]
        uc, positions, _, _ = _build_uc(gateways=gws, symbol_filters=_filters(long_step="0.1"))

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        assert len(gws[ASTER].placed) == 1
        assert (await positions.list_open())[0].long_leg.quantity == Quantity(Decimal("0.05"))

    @pytest.mark.asyncio
    async def test_trim_refused_is_half_open(self) -> None:
        gws = _gateways()
        gws[BINANCE].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.04")]
        gws[ASTER].next_order_results = [
            _result(OrderStatus.FILLED, filled="0.1"),
            _result(OrderStatus.REJECTED, detail="reduce only refused"),
        ]
        uc, positions, orders, notifier = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, HalfOpen)
        assert decision.rollback_result is not None and decision.rollback_result.status is OrderStatus.REJECTED
        assert decision.position.state is PositionState.FAILED
        assert await positions.list_open() == []
        assert _by_role(orders)[LegRole.ROLLBACK_LONG][0].state is OrderState.REJECTED
        severity, message = notifier.sent[0]
        assert severity.name == "ERROR"
        assert "HALF-OPEN" in message and "LONG 0.1" in message and "SHORT 0.04" in message

    @pytest.mark.asyncio
    async def test_trim_transport_error_is_unknown(self) -> None:
        gws = _gateways()
        gws[BINANCE].next_order_results = [_result(OrderStatus.PARTIALLY_FILLED, filled="0.04")]
        gws[ASTER].next_order_results = [_result(OrderStatus.FILLED, filled="0.1")]

        # The fake's exception queue fires on the next call regardless of which
        # order it is; the trim is the second aster order, so raise only on the
        # reduce-only one.
        async def _place(request: OrderRequest, _orig=gws[ASTER].place_order) -> OrderResult:
            if request.reduce_only:
                gws[ASTER].placed.append(request)
                raise ConnectionError("boom")
            return await _orig(request)

        gws[ASTER].place_order = _place  # type: ignore[method-assign]
        uc, _, orders, notifier = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, OpenUnknown)
        assert "trim transport error" in decision.reason
        assert _by_role(orders)[LegRole.ROLLBACK_LONG][0].state is OrderState.UNKNOWN
        assert any("UNKNOWN position" in m for _s, m in notifier.sent)


# Helpers


class TestFilledQty:
    def test_no_price_means_nothing_filled(self) -> None:
        assert _filled_qty(_result(OrderStatus.FILLED, filled="0.1", price=None)) == 0

    def test_zero_size_means_nothing_filled(self) -> None:
        assert _filled_qty(_result(OrderStatus.CANCELLED, filled="0")) == 0

    def test_size_is_the_truth(self) -> None:
        assert _filled_qty(_result(OrderStatus.PARTIALLY_FILLED, filled="0.03")) == Decimal("0.03")


class TestVenueWordForAPartial:
    @pytest.mark.asyncio
    async def test_cancelled_with_fills_is_recorded_as_a_partial(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.CANCELLED, filled="0.06", price="60050")]
        uc, positions, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Opened)
        long_order = _by_role(orders)[LegRole.OPEN_LONG][0]
        assert long_order.state is OrderState.PARTIAL
        assert long_order.filled_quantity == Quantity(Decimal("0.06"))
        assert long_order.fill_price == Price(Decimal("60050"))
        assert gws[BINANCE].placed[0].quantity == Quantity(Decimal("0.06"))
        assert (await positions.list_open())[0].long_leg.quantity == Quantity(Decimal("0.06"))

    @pytest.mark.asyncio
    async def test_cancelled_with_no_fills_is_still_a_bare_cancellation(self) -> None:
        gws = _gateways()
        gws[ASTER].next_order_results = [_result(OrderStatus.CANCELLED)]
        uc, _, orders, _ = _build_uc(gateways=gws)

        decision = await uc.execute(_request("0.1"))

        assert isinstance(decision, Rejected)
        assert _by_role(orders)[LegRole.OPEN_LONG][0].state is OrderState.CANCELLED
