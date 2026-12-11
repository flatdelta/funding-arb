"""Tests for Order persistence in OpenPositionUseCase."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.order import OrderResult, OrderStatus
from bot.application.use_cases.open_position import (
    HalfOpen,
    Opened,
    OpenPositionUseCase,
    OpenRequest,
    OpenUnknown,
    Rejected,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.order_types import FeeSource, LegRole, OrderState
from bot.domain.entities.position_types import PositionState
from bot.domain.services.config import FilterConfig
from bot.domain.services.entry_validator import EntryValidator
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.market_data.null_symbols_filters import (
    NullSymbolFiltersProvider,
)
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


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _make_opportunity(score: str = "0.8") -> ScoredOpportunity:
    stats = make_pair_stats(symbol="BTCUSDT", stability_3d="0.9", avg_apr_3d="3.0")
    return ScoredOpportunity(
        stats=stats,
        score=Ratio.from_fraction(score),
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


def _make_gateways():
    return {
        Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
    }


def _build_uc(
    *,
    gateways: dict,
    orders: FakeOrderRepository,
    positions: FakePositionRepository | None = None,
    notifier: FakeNotifier | None = None,
):
    positions = positions or FakePositionRepository()
    notifier = notifier or FakeNotifier()
    return (
        OpenPositionUseCase(
            uow_factory=make_uow_factory(positions, FakeTradeRepository(), orders),
            gateways=gateways,
            event_bus=FakeEventBus(),
            notifier=notifier,
            clock=FakeClock(current=ANCHOR),
            validator=_validator(),
            fee_provider=FakeFeeProvider(),
            positions=positions,
            max_positions=10,
            symbol_filters=NullSymbolFiltersProvider(),
        ),
        positions,
        notifier,
    )


def _request(opp: ScoredOpportunity | None = None) -> OpenRequest:
    return OpenRequest(
        opportunity=opp or _make_opportunity(),
        quantity=Quantity(Decimal("0.1")),
        live_entry_basis=SlippagePct.from_percent("0.1"),
        live_spread_hourly=Decimal("0.001"),
        min_live_spread_hourly=Decimal("0.0001"),
    )


def _filled_result(price: str = "60000") -> OrderResult:
    return OrderResult(
        request=None,  # type: ignore[arg-type]
        status=OrderStatus.FILLED,
        fill_price=Price(Decimal(price)),
        filled_quantity=Quantity(Decimal("0.1")),
        fees_paid=Money.usd("0.3"),
        exchange_order_id="ex-1",
        filled_at=ANCHOR,
    )


def _rejected_result(detail: str | None = None) -> OrderResult:
    return OrderResult(
        request=None,  # type: ignore[arg-type]
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
        reject_detail=detail,
    )


# Happy path


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_persists_two_filled_orders(self) -> None:
        orders = FakeOrderRepository()
        uc, _, _ = _build_uc(gateways=_make_gateways(), orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, Opened)
        all_orders = list(orders._by_id.values())
        assert len(all_orders) == 2
        by_role = {o.leg_role: o for o in all_orders}
        assert by_role[LegRole.OPEN_LONG].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_SHORT].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_LONG].position_id == result.position.id
        assert by_role[LegRole.OPEN_SHORT].position_id == result.position.id

    @pytest.mark.asyncio
    async def test_pending_persisted_before_submit(self) -> None:
        orders = FakeOrderRepository()
        uc, _, _ = _build_uc(gateways=_make_gateways(), orders=orders)
        await uc.execute(_request())
        pending = [s for s in orders.saves if s["state"] == "pending"]
        filled = [s for s in orders.saves if s["state"] == "filled"]
        assert len(pending) == 2
        # Each filled order may be saved more than once: first on the initial
        # fill (mark_filled -> save), then again after _reconcile_order_fees
        # applies the reconciled value (v8).
        distinct_filled = {s["client_order_id"] for s in filled}
        assert len(distinct_filled) == 2


# LONG rejected


class TestLongRejected:
    @pytest.mark.asyncio
    async def test_single_rejected_order_no_position(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("aster")].next_order_results = [_rejected_result()]

        uc, positions, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        all_orders = list(orders._by_id.values())
        assert len(all_orders) == 1
        assert all_orders[0].leg_role is LegRole.OPEN_LONG
        assert all_orders[0].state is OrderState.REJECTED
        assert len(gws[Exchange("binance")].placed) == 0
        assert len(positions._by_id) == 0


# LONG transport error


class TestLongTransportError:
    @pytest.mark.asyncio
    async def test_marks_order_and_position_unknown(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("aster")].next_place_exceptions = [TimeoutError("exchange API timed out")]

        uc, positions, notifier = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, OpenUnknown)
        all_orders = list(orders._by_id.values())
        assert len(all_orders) == 1
        assert all_orders[0].leg_role is LegRole.OPEN_LONG
        assert all_orders[0].state is OrderState.UNKNOWN
        assert all_orders[0].error_code == "TimeoutError"

        assert next(iter(positions._by_id.values())).state is PositionState.UNKNOWN
        assert len(gws[Exchange("binance")].placed) == 0
        assert any("UNKNOWN" in msg for _sev, msg in notifier.sent)


# SHORT rejected, rollback ok


class TestShortRejectedRollbackOk:
    @pytest.mark.asyncio
    async def test_three_orders_with_rollback_filled(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("binance")].next_order_results = [_rejected_result()]
        # LONG: default FILLED on both calls (no queue needed; fake synth handles it)

        uc, _, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        all_orders = list(orders._by_id.values())
        assert len(all_orders) == 3
        by_role = {o.leg_role: o for o in all_orders}
        assert by_role[LegRole.OPEN_LONG].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_SHORT].state is OrderState.REJECTED
        assert by_role[LegRole.ROLLBACK_LONG].state is OrderState.FILLED

    @pytest.mark.asyncio
    async def test_rejection_names_failing_venue_and_keeps_its_error_text(self) -> None:
        """The decision must say WHICH venue refused (the orchestrator cools (symbol, venue), not just
        this pair) and the venue's own error text must land on orders.error_message - the generic
        "gateway returned status=rejected" made the FOLKS/ACE forensics depend entirely on log
        retention.
        """
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("binance")].next_order_results = [
            _rejected_result(detail='lighter {"code":21613,"message":"invalid margin mode"}')
        ]

        uc, _, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        assert result.failed_exchanges == ("binance",)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert "invalid margin mode" in (by_role[LegRole.OPEN_SHORT].error_message or "")

    @pytest.mark.asyncio
    async def test_rollback_round_trip_fees_reconciled(self) -> None:
        """A rolled-back entry never becomes an OPEN position, so the periodic fee-reconcile loop never
        revisits its orders.
        """

        class _AnyOrderFees(dict):
            """fee_lookups keyed by client_order_id, which the use case generates - answer every lookup
            instead of pre-seeding ids.
            """

            def get(self, key, default=None):
                return Money.usd("0.15")

        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("binance")].next_order_results = [_rejected_result()]
        gws[Exchange("aster")].fee_lookups = _AnyOrderFees()

        uc, _, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        looked_up = {cid for _sym, cid, _ts in gws[Exchange("aster")].fetch_order_fees_calls}
        assert by_role[LegRole.OPEN_LONG].client_order_id in looked_up
        assert by_role[LegRole.ROLLBACK_LONG].client_order_id in looked_up
        for role in (LegRole.OPEN_LONG, LegRole.ROLLBACK_LONG):
            assert by_role[role].fees_source is FeeSource.EXCHANGE
            assert by_role[role].fees_paid.amount == Decimal("0.15")


# SHORT transport error (critical: no rollback attempted)


class TestShortTransportError:
    @pytest.mark.asyncio
    async def test_no_rollback_attempted(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("binance")].next_place_exceptions = [ConnectionError("down")]

        uc, positions, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, OpenUnknown)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.OPEN_LONG].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_SHORT].state is OrderState.UNKNOWN
        assert LegRole.ROLLBACK_LONG not in by_role
        assert len(gws[Exchange("aster")].placed) == 1  # LONG called once, no rollback
        assert next(iter(positions._by_id.values())).state is PositionState.UNKNOWN


# SHORT rejected, rollback rejected -> HalfOpen + FAILED


class TestRollbackRejected:
    @pytest.mark.asyncio
    async def test_half_open_with_failed_position(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("aster")].next_order_results = [_filled_result(), _rejected_result()]
        gws[Exchange("binance")].next_order_results = [_rejected_result()]

        uc, positions, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, HalfOpen)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.OPEN_LONG].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_SHORT].state is OrderState.REJECTED
        assert by_role[LegRole.ROLLBACK_LONG].state is OrderState.REJECTED
        assert next(iter(positions._by_id.values())).state is PositionState.FAILED

    @pytest.mark.asyncio
    async def test_half_open_long_fees_are_reconciled(self) -> None:
        """The long is a real fill on a FAILED position; no OPEN walk will ever price it."""

        class _AnyOrderFees(dict):
            def get(self, key, default=None):
                return Money.usd("0.117")

        orders = FakeOrderRepository()
        gws = _make_gateways()
        gws[Exchange("aster")].next_order_results = [_filled_result(), _rejected_result()]
        gws[Exchange("aster")].fee_lookups = _AnyOrderFees()
        gws[Exchange("binance")].next_order_results = [_rejected_result()]

        uc, _, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, HalfOpen)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        long_order = by_role[LegRole.OPEN_LONG]
        assert long_order.fees_source is FeeSource.EXCHANGE
        assert long_order.fees_paid.amount == Decimal("0.117")
        looked_up = {cid for _sym, cid, _ts in gws[Exchange("aster")].fetch_order_fees_calls}
        assert long_order.client_order_id in looked_up
        # The rejected rollback filled nothing - nothing to look up.
        assert by_role[LegRole.ROLLBACK_LONG].client_order_id not in looked_up


# SHORT rejected, rollback transport error -> OpenUnknown


class TestRollbackTransportError:
    @pytest.mark.asyncio
    async def test_rollback_transport_error_yields_unknown(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        long_gw = gws[Exchange("aster")]
        short_gw = gws[Exchange("binance")]

        # LONG: first call FILLED (fake default), second call (rollback) raises.
        call_count = [0]
        orig_place = long_gw.place_order

        async def long_place_second_raises(req):
            call_count[0] += 1
            if call_count[0] == 2:
                raise ConnectionError("rollback disconnect")
            return await orig_place(req)

        long_gw.place_order = long_place_second_raises  # type: ignore[method-assign]
        short_gw.next_order_results = [_rejected_result()]

        uc, positions, _ = _build_uc(gateways=gws, orders=orders)
        result = await uc.execute(_request())

        assert isinstance(result, OpenUnknown)
        by_role = {o.leg_role: o for o in orders._by_id.values()}
        assert by_role[LegRole.OPEN_LONG].state is OrderState.FILLED
        assert by_role[LegRole.OPEN_SHORT].state is OrderState.REJECTED
        assert by_role[LegRole.ROLLBACK_LONG].state is OrderState.UNKNOWN
        assert next(iter(positions._by_id.values())).state is PositionState.UNKNOWN


# Pre-trade rejection -> 0 orders


class TestPreTradeRejection:
    @pytest.mark.asyncio
    async def test_score_too_low_creates_no_orders(self) -> None:
        orders = FakeOrderRepository()
        gws = _make_gateways()
        uc, _, _ = _build_uc(gateways=gws, orders=orders)
        low = _make_opportunity(score="0.1")
        result = await uc.execute(_request(opp=low))

        assert isinstance(result, Rejected)
        assert len(orders._by_id) == 0
        assert len(gws[Exchange("aster")].placed) == 0
        assert len(gws[Exchange("binance")].placed) == 0
