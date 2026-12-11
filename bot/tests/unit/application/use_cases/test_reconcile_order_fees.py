"""Tests for ReconcileOrderFeesUseCase (A2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.use_cases.reconcile_order_fees import (
    FeeReconcileRequest,
    ReconcileOrderFeesUseCase,
)
from bot.domain.entities.order import Order
from bot.domain.entities.order_types import FeeSource, LegRole
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.services.config import FeeSchedule
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import FeeRate, SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeOrderRepository,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


NOW = datetime(2026, 5, 19, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position() -> Position:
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
        occurred_at=NOW - timedelta(hours=2),
    )
    pos.pull_events()
    return pos


def _filled_order(
    *,
    position_id,
    exchange: str = "aster",
    leg_role: LegRole = LegRole.OPEN_LONG,
    fees_paid: Money | None = None,
    fees_source: FeeSource = FeeSource.INLINE,
    filled_age_sec: int = 600,  # 10 min - past 3-min default min_age
) -> Order:
    fees_paid = fees_paid if fees_paid is not None else Money.zero()
    o = Order.new_pending(
        leg_role=leg_role,
        exchange=Exchange(exchange),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG if leg_role is LegRole.OPEN_LONG else Side.SHORT,
        order_type="market",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=position_id,
        created_at=NOW - timedelta(seconds=filled_age_sec),
    )
    # mark_filled rejects INLINE-when-amount=0 by silently mapping to UNKNOWN,
    # so we explicitly pass fees_source and ensure mark_filled honours it.
    o.mark_filled(
        exchange_order_id="x-1",
        fill_price=Price.of("60000"),
        filled_quantity=Quantity(Decimal("0.1")),
        fees_paid=fees_paid,
        occurred_at=NOW - timedelta(seconds=filled_age_sec),
        fees_source=fees_source if fees_source is not FeeSource.UNKNOWN else FeeSource.UNKNOWN,
    )
    return o


def _make_uc(
    *,
    orders: FakeOrderRepository,
    positions: FakePositionRepository,
    gateways: dict,
    fee_provider: FakeFeeProvider | None = None,
) -> ReconcileOrderFeesUseCase:
    return ReconcileOrderFeesUseCase(
        uow_factory=make_uow_factory(positions, FakeTradeRepository(), orders),
        gateways=gateways,
        fee_provider=fee_provider or FakeFeeProvider(),
        clock=FakeClock(current=NOW),
    )


# Reconcile happy paths


class TestReconcile:
    @pytest.mark.asyncio
    async def test_reconciles_inline_zero_with_exchange_value(self) -> None:
        """INLINE-zero entry order gets refreshed to EXCHANGE/0.05 from gateway."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.05"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.reconciled) == 1
        r = report.reconciled[0]
        assert r.order_id == order.id.value
        assert r.exchange == "aster"
        assert r.from_source == FeeSource.INLINE.value
        assert r.to_source == FeeSource.EXCHANGE.value
        assert r.from_fees == Decimal("0")
        assert r.to_fees == Decimal("0.05")

        reloaded = await orders.get(order.id)
        assert reloaded is not None
        assert reloaded.fees_source is FeeSource.EXCHANGE
        assert reloaded.fees_paid.amount == Decimal("0.05")

        # Position aggregate must reflect the order delta - without this the
        # /positions/open API would still report total_fees_usd=0 even though
        # the order rows now carry correct fees.
        assert report.positions_updated == 1
        reloaded_pos = await positions.get(pos.id)
        assert reloaded_pos is not None
        assert reloaded_pos.fees_paid.amount == Decimal("0.05")

    @pytest.mark.asyncio
    async def test_no_change_when_inline_positive_and_gateway_returns_none(self) -> None:
        """Positive INLINE blocks DEFAULT (provenance)."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money(Decimal("0.04")),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        # Gateway returns None for the lookup -> helper falls back to a DEFAULT
        # estimate.
        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.reconciled == []
        # The candidate was still considered (not skipped up-front).
        assert report.skipped_already_exchange == 0
        assert report.skipped_too_recent == 0
        assert report.skipped_no_gateway == 0
        assert report.failed_lookup == 0
        # No order changed -> no position aggregate update either.
        assert report.positions_updated == 0

        reloaded = await orders.get(order.id)
        assert reloaded is not None
        assert reloaded.fees_source is FeeSource.INLINE
        assert reloaded.fees_paid.amount == Decimal("0.04")
        reloaded_pos = await positions.get(pos.id)
        assert reloaded_pos is not None
        assert reloaded_pos.fees_paid == Money.zero()

    @pytest.mark.asyncio
    async def test_reconciles_inline_zero_with_default_when_gateway_returns_none(self) -> None:
        """Gateway returns None -> DEFAULT fallback applies taker * notional."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        # Gateway with no fee_lookups -> fetch_order_fees returns None.
        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        # FakeFeeProvider default: taker=5bps -> 60000 * 0.1 * 0.0005 = 3.0
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.reconciled) == 1
        r = report.reconciled[0]
        assert r.to_source == FeeSource.DEFAULT.value
        assert r.to_fees == Decimal("3.0")

        reloaded = await orders.get(order.id)
        assert reloaded is not None
        assert reloaded.fees_source is FeeSource.DEFAULT
        assert reloaded.fees_paid.amount == Decimal("3.0")


# Skip paths


class TestSkips:
    @pytest.mark.asyncio
    async def test_skips_order_younger_than_min_age(self) -> None:
        """Order filled 1 min ago, min_age=3 min -> skipped, no gateway call."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
            filled_age_sec=60,  # 1 min < 3 min cutoff
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.reconciled == []
        assert report.skipped_too_recent == 1
        assert len(gw.fetch_order_fees_calls) == 0

    @pytest.mark.asyncio
    async def test_skips_order_already_exchange_source(self) -> None:
        """An EXCHANGE-source order is the authoritative end state -> skip."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money(Decimal("0.05")),
            fees_source=FeeSource.DEFAULT,  # mark_filled refuses EXCHANGE; promote below
        )
        # Promote to EXCHANGE via the proper reconciler path.
        order.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.05")),
            source=FeeSource.EXCHANGE,
            occurred_at=NOW - timedelta(minutes=10),
        )
        assert order.fees_source is FeeSource.EXCHANGE

        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.reconciled == []
        assert report.skipped_already_exchange == 1
        assert len(gw.fetch_order_fees_calls) == 0

    @pytest.mark.asyncio
    async def test_skips_when_no_gateway_for_exchange(self) -> None:
        """Order on exchange not in gateways dict -> no_gateway counter."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            exchange="lighter",  # not in gateways
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        uc = _make_uc(orders=orders, positions=positions, gateways={})
        report = await uc.execute()

        assert report.reconciled == []
        assert report.skipped_no_gateway == 1

    @pytest.mark.asyncio
    async def test_walks_all_open_positions_skips_closed(self) -> None:
        """Two OPEN + one (non-open) position -> only opens' orders queried."""
        # Build two open positions.
        pos1 = _open_position()
        pos2 = Position.new(symbol=Symbol("ETHUSDT"), pair=_pair())
        pos2.open(
            long_fill=LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("1.0")),
                price=Price.of("3000"),
            ),
            short_fill=LegFill(
                exchange="binance",
                side=Side.SHORT,
                quantity=Quantity(Decimal("-1.0")),
                price=Price.of("3010"),
            ),
            entry_slippage=SlippagePct.from_percent("-0.01"),
            occurred_at=NOW - timedelta(hours=3),
        )
        pos2.pull_events()

        pos_pending = Position.new(symbol=Symbol("SOLUSDT"), pair=_pair())

        positions = FakePositionRepository()
        await positions.save(pos1)
        await positions.save(pos2)
        await positions.save(pos_pending)

        orders = FakeOrderRepository()
        order1 = _filled_order(
            position_id=pos1.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        order2 = _filled_order(
            position_id=pos2.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        # An order belonging to a non-OPEN position - must be ignored.
        order_pending = _filled_order(
            position_id=pos_pending.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        await orders.save(order1)
        await orders.save(order2)
        await orders.save(order_pending)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order1.client_order_id] = Money(Decimal("0.05"))
        gw.fee_lookups[order2.client_order_id] = Money(Decimal("0.10"))
        # No lookup for order_pending - and we'll verify it wasn't called.

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert len(report.reconciled) == 2
        touched_ids = {r.order_id for r in report.reconciled}
        assert order1.id.value in touched_ids
        assert order2.id.value in touched_ids
        assert order_pending.id.value not in touched_ids

        # PENDING-position order should not have been touched.
        reloaded_pending = await orders.get(order_pending.id)
        assert reloaded_pending is not None
        assert reloaded_pending.fees_source is FeeSource.INLINE
        assert reloaded_pending.fees_paid == Money.zero()

    @pytest.mark.asyncio
    async def test_skips_non_filled_orders(self) -> None:
        """PENDING / CANCELLED orders are not candidates."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        # PENDING order attached to the open position.
        o_pending = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=pos.id,
            created_at=NOW - timedelta(minutes=10),
        )
        # CANCELLED order: needs to walk through SUBMITTED first.
        o_cancelled = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="limit",
            quantity=Quantity(Decimal("0.1")),
            limit_price=Price.of("59000"),
            position_id=pos.id,
            created_at=NOW - timedelta(minutes=10),
        )
        o_cancelled.mark_submitted(exchange_order_id="x-2", occurred_at=NOW - timedelta(minutes=10))
        o_cancelled.mark_cancelled(occurred_at=NOW - timedelta(minutes=5))

        orders = FakeOrderRepository()
        await orders.save(o_pending)
        await orders.save(o_cancelled)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.reconciled == []
        assert report.skipped_already_exchange == 0
        assert report.skipped_too_recent == 0
        assert len(gw.fetch_order_fees_calls) == 0


# Failure path


class TestFailures:
    @pytest.mark.asyncio
    async def test_gateway_raises_increments_failed_lookup(self) -> None:
        """Gateway raises -> use case continues, failed_lookup counter increments."""
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        # Make the gateway lookup hit, but the helper's persist hook explode.
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.05"))

        # Inject a broken save: orders.save raises.
        original_save = orders.save

        async def _explode(o):  # type: ignore[no-untyped-def]
            raise RuntimeError("simulated repo failure")

        orders.save = _explode  # type: ignore[assignment]

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        # Restore for any cleanup.
        orders.save = original_save  # type: ignore[assignment]

        assert report.reconciled == []
        assert report.failed_lookup == 1


# Position aggregate updates


class TestPositionAggregate:
    """The whole reason this loop exists is that ``/positions/open`` reads ``positions.fees_paid_usd``,
    not ``sum(orders.fees_paid_usd)``.
    """

    @pytest.mark.asyncio
    async def test_sums_deltas_from_both_legs_into_position(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        long_order = _filled_order(
            position_id=pos.id,
            exchange="aster",
            leg_role=LegRole.OPEN_LONG,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        short_order = _filled_order(
            position_id=pos.id,
            exchange="binance",
            leg_role=LegRole.OPEN_SHORT,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(long_order)
        await orders.save(short_order)

        gw_aster = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw_aster.fee_lookups[long_order.client_order_id] = Money(Decimal("0.05"))
        gw_binance = FakeExchangeGateway(exchange_name=Exchange("binance"))
        gw_binance.fee_lookups[short_order.client_order_id] = Money(Decimal("0.10"))

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): gw_aster, Exchange("binance"): gw_binance},
        )
        report = await uc.execute()

        assert len(report.reconciled) == 2
        assert report.positions_updated == 1

        reloaded_pos = await positions.get(pos.id)
        assert reloaded_pos is not None
        assert reloaded_pos.fees_paid.amount == Decimal("0.15")

    @pytest.mark.asyncio
    async def test_position_update_isolated_per_position(self) -> None:
        """Two open positions, each with one INLINE-zero order - each gets its own fees aggregate
        updated to its own order's reconciled value.
        """
        pos1 = _open_position()
        pos2 = Position.new(symbol=Symbol("ETHUSDT"), pair=_pair())
        pos2.open(
            long_fill=LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("1.0")),
                price=Price.of("3000"),
            ),
            short_fill=LegFill(
                exchange="binance",
                side=Side.SHORT,
                quantity=Quantity(Decimal("-1.0")),
                price=Price.of("3010"),
            ),
            entry_slippage=SlippagePct.from_percent("-0.01"),
            occurred_at=NOW - timedelta(hours=3),
        )
        pos2.pull_events()

        positions = FakePositionRepository()
        await positions.save(pos1)
        await positions.save(pos2)

        order1 = _filled_order(
            position_id=pos1.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        order2 = _filled_order(
            position_id=pos2.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order1)
        await orders.save(order2)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order1.client_order_id] = Money(Decimal("0.05"))
        gw.fee_lookups[order2.client_order_id] = Money(Decimal("0.07"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.positions_updated == 2
        reloaded1 = await positions.get(pos1.id)
        reloaded2 = await positions.get(pos2.id)
        assert reloaded1 is not None and reloaded2 is not None
        assert reloaded1.fees_paid.amount == Decimal("0.05")
        assert reloaded2.fees_paid.amount == Decimal("0.07")

    @pytest.mark.asyncio
    async def test_position_closed_mid_sweep_logs_and_skips(self) -> None:
        """If a position closes between the order reconcile (commits to its own UoW) and the position
        aggregate update (separate UoW), record_fees raises InvalidPositionTransitionError.
        """
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(
            position_id=pos.id,
            fees_paid=Money.zero(),
            fees_source=FeeSource.INLINE,
        )
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.05"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})

        # Race the close: hook positions.get so when the use case asks for the
        # position during the aggregate-update step, the fake repo returns a
        # closed copy.
        original_get = positions.get

        async def _get_closed(position_id):  # type: ignore[no-untyped-def]
            real = await original_get(position_id)
            if real is None:
                return None
            real.close(
                long_exit_price=Price.of("60010"),
                short_exit_price=Price.of("60000"),
                reason=ExitReason.MANUAL,
                occurred_at=NOW,
            )
            real.pull_events()
            return real

        positions.get = _get_closed  # type: ignore[assignment]

        report = await uc.execute()

        # Order was reconciled (its own UoW committed via _persist).
        assert len(report.reconciled) == 1
        assert report.positions_updated == 0


# Request defaults


class TestRequestDefaults:
    def test_default_request_has_3min_min_age(self) -> None:
        req = FeeReconcileRequest()
        assert req.min_order_age == timedelta(minutes=3)


def _exchange_zero_order(*, position_id):
    """An order carrying the poisoned state: EXCHANGE-sourced 0.00."""
    o = _filled_order(position_id=position_id, fees_paid=Money.zero(), fees_source=FeeSource.UNKNOWN)
    o.apply_reconciled_fees(fees_paid=Money.zero(), source=FeeSource.EXCHANGE, occurred_at=NOW)
    assert o.fees_source is FeeSource.EXCHANGE
    return o


class TestExchangeZeroIsRetried:
    """An EXCHANGE-stamped zero is a lookup that raced the venue's trade indexer, not a free trade."""

    @pytest.mark.asyncio
    async def test_zero_stamped_exchange_is_reconciled_on_a_later_sweep(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _exchange_zero_order(position_id=pos.id)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.3652"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.skipped_already_exchange == 0
        assert [r.to_fees for r in report.reconciled] == [Decimal("0.3652")]
        reloaded = await orders.get(order.id)
        assert reloaded is not None
        assert reloaded.fees_paid.amount == Decimal("0.3652")

    @pytest.mark.asyncio
    async def test_zero_on_a_zero_fee_venue_is_left_alone(self) -> None:
        # lighter's free tier really is 0/0 - re-querying it every sweep
        # forever would burn rate limit to confirm a value we already have.
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _exchange_zero_order(position_id=pos.id)
        orders = FakeOrderRepository()
        await orders.save(order)

        fee_provider = FakeFeeProvider(
            overrides={Exchange("aster"): FeeSchedule(maker=FeeRate.from_bps(0), taker=FeeRate.from_bps(0))}
        )
        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.3652"))

        uc = _make_uc(
            orders=orders,
            positions=positions,
            gateways={Exchange("aster"): gw},
            fee_provider=fee_provider,
        )
        report = await uc.execute()

        assert report.skipped_already_exchange == 1
        assert report.reconciled == []

    @pytest.mark.asyncio
    async def test_positive_exchange_value_is_still_skipped(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)

        order = _filled_order(position_id=pos.id, fees_paid=Money.zero(), fees_source=FeeSource.UNKNOWN)
        order.apply_reconciled_fees(fees_paid=Money(Decimal("0.05")), source=FeeSource.EXCHANGE, occurred_at=NOW)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.skipped_already_exchange == 1
        assert report.reconciled == []


# Stranded fills


def _failed_position() -> Position:
    pos = Position.new(symbol=Symbol("ZBTUSDT"), pair=_pair())
    pos.mark_failed(occurred_at=NOW - timedelta(hours=1))
    pos.pull_events()
    return pos


def _closed_position() -> Position:
    pos = _open_position()
    pos.close(
        long_exit_price=Price.of("60010"),
        short_exit_price=Price.of("60000"),
        reason=ExitReason.MANUAL,
        occurred_at=NOW - timedelta(hours=1),
    )
    pos.pull_events()
    return pos


class TestStrandedFills:
    """Fills that no OPEN position leads to."""

    @pytest.mark.asyncio
    async def test_rolled_back_pair_without_a_position_row_is_reconciled(self) -> None:
        """A clean rollback persists no Position: both orders point at an id that was never written."""
        pid = PositionId.generate()
        open_leg = _filled_order(position_id=pid, fees_source=FeeSource.UNKNOWN)
        rollback = _filled_order(position_id=pid, leg_role=LegRole.ROLLBACK_LONG, fees_source=FeeSource.UNKNOWN)
        orders = FakeOrderRepository()
        await orders.save(open_leg)
        await orders.save(rollback)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[open_leg.client_order_id] = Money(Decimal("0.1171"))
        gw.fee_lookups[rollback.client_order_id] = Money(Decimal("0.1170"))

        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.stranded_candidates == 2
        assert report.positions_updated == 0
        assert {r.order_id for r in report.reconciled} == {open_leg.id.value, rollback.id.value}
        for o in (open_leg, rollback):
            reloaded = await orders.get(o.id)
            assert reloaded is not None
            assert reloaded.fees_source is FeeSource.EXCHANGE
        assert (await orders.get(open_leg.id)).fees_paid.amount == Decimal("0.1171")  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_failed_half_open_fill_is_reconciled(self) -> None:
        pos = _failed_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        order = _filled_order(position_id=pos.id, fees_source=FeeSource.UNKNOWN)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.117"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.stranded_candidates == 1
        assert [r.to_source for r in report.reconciled] == [FeeSource.EXCHANGE.value]
        # FAILED has no live aggregate to keep in step - the order row is the record.
        assert report.positions_updated == 0

    @pytest.mark.asyncio
    async def test_closed_position_fill_is_sealed(self) -> None:
        """The trade row already carries a CLOSED position's fee total; a late upgrade on one order
        would leave the two disagreeing.
        """
        pos = _closed_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        order = _filled_order(position_id=pos.id, fees_paid=Money(Decimal("3")), fees_source=FeeSource.DEFAULT)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.117"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.skipped_sealed == 1
        assert report.stranded_candidates == 0
        assert report.reconciled == []
        assert gw.fetch_order_fees_calls == []

    @pytest.mark.asyncio
    async def test_in_flight_positions_are_left_to_their_use_case(self) -> None:
        """PENDING and UNKNOWN positions still have a use case holding the order object; the sweep must
        not write under it.
        """
        pending = Position.new(symbol=Symbol("SOLUSDT"), pair=_pair())
        unknown = Position.new(symbol=Symbol("ETHUSDT"), pair=_pair())
        unknown.mark_unknown(occurred_at=NOW - timedelta(minutes=30))
        positions = FakePositionRepository()
        await positions.save(pending)
        await positions.save(unknown)
        orders = FakeOrderRepository()
        for pos in (pending, unknown):
            await orders.save(_filled_order(position_id=pos.id, fees_source=FeeSource.UNKNOWN))

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.stranded_candidates == 0
        assert report.reconciled == []
        assert gw.fetch_order_fees_calls == []

    @pytest.mark.asyncio
    async def test_open_position_orders_are_walked_once(self) -> None:
        pos = _open_position()
        positions = FakePositionRepository()
        await positions.save(pos)
        order = _filled_order(position_id=pos.id, fees_source=FeeSource.INLINE)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.05"))

        uc = _make_uc(orders=orders, positions=positions, gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.stranded_candidates == 0
        assert len(report.reconciled) == 1
        assert len(gw.fetch_order_fees_calls) == 1
        assert report.positions_updated == 1

    @pytest.mark.asyncio
    async def test_min_age_and_lookback_bound_the_pass(self) -> None:
        pid = PositionId.generate()
        too_young = _filled_order(position_id=pid, fees_source=FeeSource.UNKNOWN, filled_age_sec=60)
        too_old = _filled_order(position_id=pid, fees_source=FeeSource.UNKNOWN, filled_age_sec=2 * 86_400)
        orders = FakeOrderRepository()
        await orders.save(too_young)
        await orders.save(too_old)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        # The young one is a candidate the age gate holds back; the old one is
        # outside the lookback and never listed at all.
        assert report.stranded_candidates == 1
        assert report.skipped_too_recent == 1
        assert gw.fetch_order_fees_calls == []

    @pytest.mark.asyncio
    async def test_zero_lookback_disables_the_pass(self) -> None:
        pid = PositionId.generate()
        order = _filled_order(position_id=pid, fees_source=FeeSource.UNKNOWN)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.117"))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute(FeeReconcileRequest(stranded_lookback=timedelta(0)))

        assert report.stranded_candidates == 0
        assert report.reconciled == []

    @pytest.mark.asyncio
    async def test_silent_venue_leaves_the_estimate_and_stops_rewriting(self) -> None:
        """No answer -> the configured-rate DEFAULT lands once (recorded as assumed, never re-zeroed);
        the next sweep asks again but finds nothing new to write.
        """
        pid = PositionId.generate()
        order = _filled_order(position_id=pid, fees_source=FeeSource.UNKNOWN)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))  # no fee_lookups -> None
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})

        first = await uc.execute()
        assert [(r.from_source, r.to_source) for r in first.reconciled] == [("unknown", "default")]
        reloaded = await orders.get(order.id)
        assert reloaded is not None
        assert reloaded.fees_paid.amount == Decimal("3.0")  # 60000 x 0.1 x 5 bps
        saves_after_first = len(orders.saves)

        second = await uc.execute()
        assert second.stranded_candidates == 1
        assert second.reconciled == []
        assert len(orders.saves) == saves_after_first
        assert len(gw.fetch_order_fees_calls) == 2

        # A venue that wakes up still wins over the estimate.
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.117"))
        third = await uc.execute()
        assert [(r.from_source, r.to_source) for r in third.reconciled] == [("default", "exchange")]

    @pytest.mark.asyncio
    async def test_a_fill_with_no_position_id_at_all_is_stranded(self) -> None:
        """Nothing stamps a position on it and nothing else will look."""
        order = _filled_order(position_id=None, fees_source=FeeSource.UNKNOWN)
        orders = FakeOrderRepository()
        await orders.save(order)

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))
        gw.fee_lookups[order.client_order_id] = Money(Decimal("0.117"))
        uc = _make_uc(orders=orders, positions=FakePositionRepository(), gateways={Exchange("aster"): gw})
        report = await uc.execute()

        assert report.stranded_candidates == 1
        assert [r.to_source for r in report.reconciled] == [FeeSource.EXCHANGE.value]
