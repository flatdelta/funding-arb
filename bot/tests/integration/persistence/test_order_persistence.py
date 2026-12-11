"""Integration tests for the Orders table and SqlAlchemyOrderRepository."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import LegRole, OrderId, OrderState
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _make_order(
    *,
    leg_role: LegRole = LegRole.OPEN_LONG,
    symbol: str = "BTCUSDT",
    exchange: str = "binance",
    order_type: str = "market",
    limit_price: str | None = None,
    qty: str = "0.1",
    position_id: PositionId | None = None,
    created_at: datetime = T0,
    id: OrderId | None = None,
) -> Order:
    return Order.new_pending(
        id=id,
        leg_role=leg_role,
        exchange=Exchange(exchange),
        symbol=Symbol(symbol),
        side=Side.LONG,
        order_type=order_type,
        quantity=Quantity(Decimal(qty)),
        limit_price=Price(Decimal(limit_price)) if limit_price else None,
        position_id=position_id,
        created_at=created_at,
    )


# Order Repository - roundtrip


class TestOrderRoundtrip:
    @pytest.mark.asyncio
    async def test_save_and_load_pending_order(self, uow_factory):
        order = _make_order()
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.orders.get(order.id)
            await uow.commit()

        assert loaded is not None
        assert loaded.id == order.id
        assert loaded.client_order_id == order.client_order_id
        assert loaded.state is OrderState.PENDING
        assert loaded.leg_role is LegRole.OPEN_LONG
        assert loaded.exchange == Exchange("binance")
        assert loaded.symbol == Symbol("BTCUSDT")
        assert loaded.quantity.value == Decimal("0.1")
        assert loaded.limit_price is None
        assert loaded.exchange_order_id is None
        assert loaded.fill_price is None
        assert loaded.filled_quantity is None
        assert loaded.fees_paid == Money.zero()

    @pytest.mark.asyncio
    async def test_save_and_load_preserves_decimal_precision(self, uow_factory):
        # Very precise values; Position tests already prove DecimalString works
        # - this checks the Order columns use the same type.
        order = _make_order(
            qty="0.123456789012345678",
            limit_price="60000.987654321098765432",
            order_type="limit",
        )
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.orders.get(order.id)
            await uow.commit()

        assert loaded is not None
        assert loaded.quantity.value == Decimal("0.123456789012345678")
        assert loaded.limit_price is not None
        assert loaded.limit_price.value == Decimal("60000.987654321098765432")

    @pytest.mark.asyncio
    async def test_update_persists_latest_state(self, uow_factory):
        order = _make_order()

        # Save PENDING
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        # Mutate and re-save
        order.mark_filled(
            exchange_order_id="binance-987",
            fill_price=Price(Decimal("60000.5")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("3.00"),
            occurred_at=T0 + timedelta(seconds=1),
        )
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        # Load and check
        async with uow_factory() as uow:
            loaded = await uow.orders.get(order.id)
            await uow.commit()

        assert loaded is not None
        assert loaded.state is OrderState.FILLED
        assert loaded.exchange_order_id == "binance-987"
        assert loaded.fill_price == Price(Decimal("60000.5"))
        assert loaded.filled_quantity == Quantity(Decimal("0.1"))
        assert loaded.fees_paid == Money.usd("3.00")
        assert loaded.filled_at is not None

    @pytest.mark.asyncio
    async def test_get_missing_returns_none(self, uow_factory):
        async with uow_factory() as uow:
            loaded = await uow.orders.get(OrderId("no-such-order"))
            await uow.commit()
        assert loaded is None


# Lookup by client_order_id


class TestClientOrderIdLookup:
    @pytest.mark.asyncio
    async def test_find_by_client_order_id(self, uow_factory):
        order = _make_order()
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.orders.get_by_client_order_id(order.client_order_id)
            await uow.commit()

        assert loaded is not None
        assert loaded.id == order.id

    @pytest.mark.asyncio
    async def test_find_by_client_order_id_missing(self, uow_factory):
        async with uow_factory() as uow:
            loaded = await uow.orders.get_by_client_order_id("never-existed")
            await uow.commit()
        assert loaded is None


# Listing queries


class TestListByPosition:
    @pytest.mark.asyncio
    async def test_list_by_position_orders_by_created_at(self, uow_factory):
        pid = PositionId.generate()
        other_pid = PositionId.generate()

        # Three orders linked to pid at different times, one to other_pid.
        o1 = _make_order(position_id=pid, created_at=T0)
        o2 = _make_order(position_id=pid, created_at=T0 + timedelta(seconds=5))
        o3 = _make_order(position_id=pid, created_at=T0 + timedelta(seconds=10))
        o4 = _make_order(position_id=other_pid, created_at=T0)

        async with uow_factory() as uow:
            for o in (o1, o2, o3, o4):
                await uow.orders.save(o)
            await uow.commit()

        async with uow_factory() as uow:
            results = await uow.orders.list_by_position(pid)
            await uow.commit()

        assert [r.id for r in results] == [o1.id, o2.id, o3.id]

    @pytest.mark.asyncio
    async def test_list_by_position_empty(self, uow_factory):
        async with uow_factory() as uow:
            results = await uow.orders.list_by_position(PositionId.generate())
            await uow.commit()
        assert list(results) == []


class TestListByState:
    @pytest.mark.asyncio
    async def test_filter_by_state(self, uow_factory):
        pending = _make_order()
        submitted = _make_order()
        submitted.mark_submitted(exchange_order_id="x", occurred_at=T0)
        filled = _make_order()
        filled.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )

        async with uow_factory() as uow:
            for o in (pending, submitted, filled):
                await uow.orders.save(o)
            await uow.commit()

        async with uow_factory() as uow:
            pending_res = await uow.orders.list_by_state(OrderState.PENDING)
            submitted_res = await uow.orders.list_by_state(OrderState.SUBMITTED)
            filled_res = await uow.orders.list_by_state(OrderState.FILLED)
            await uow.commit()

        assert {r.id for r in pending_res} == {pending.id}
        assert {r.id for r in submitted_res} == {submitted.id}
        assert {r.id for r in filled_res} == {filled.id}


class TestReconciliationQuery:
    @pytest.mark.asyncio
    async def test_list_pending_or_submitted_older_than(self, uow_factory):
        # Orders at different ages & states.
        old_pending = _make_order(created_at=T0 - timedelta(minutes=10))
        young_pending = _make_order(created_at=T0 - timedelta(seconds=1))

        old_submitted = _make_order(created_at=T0 - timedelta(minutes=5))
        old_submitted.mark_submitted(exchange_order_id="x", occurred_at=T0 - timedelta(minutes=5))

        old_filled = _make_order(created_at=T0 - timedelta(minutes=5))
        old_filled.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0 - timedelta(minutes=5),
        )

        async with uow_factory() as uow:
            for o in (old_pending, young_pending, old_submitted, old_filled):
                await uow.orders.save(o)
            await uow.commit()

        # cutoff = 1 minute ago: old_pending and old_submitted should appear
        # (both have updated_at > 1 min ago); filled is terminal, excluded.
        cutoff = T0 - timedelta(seconds=30)
        async with uow_factory() as uow:
            stale = await uow.orders.list_pending_or_submitted_older_than(cutoff=cutoff)
            await uow.commit()

        ids = {r.id for r in stale}
        assert old_pending.id in ids
        assert old_submitted.id in ids
        assert young_pending.id not in ids  # too recent
        assert old_filled.id not in ids  # terminal

    @pytest.mark.asyncio
    async def test_list_filled_since_reaches_fills_with_no_open_position(self, uow_factory):
        """The fee sweep needs fills by time, not by position."""
        older = _make_order(id=OrderId("older"), created_at=T0 - timedelta(hours=3))
        recent = _make_order(id=OrderId("recent"), created_at=T0 - timedelta(minutes=20))
        pending = _make_order(id=OrderId("pending"), created_at=T0 - timedelta(minutes=5))
        for o, filled_at in ((older, T0 - timedelta(hours=3)), (recent, T0 - timedelta(minutes=20))):
            o.mark_filled(
                exchange_order_id=f"exch-{o.id.value}",
                fill_price=Price(Decimal("100")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.zero(),
                occurred_at=filled_at,
            )
        async with uow_factory() as uow:
            for o in (older, recent, pending):
                await uow.orders.save(o)
            await uow.commit()

        async with uow_factory() as uow:
            since_hour = await uow.orders.list_filled_since(since=T0 - timedelta(hours=1))
            since_day = await uow.orders.list_filled_since(since=T0 - timedelta(days=1))

        assert [o.id.value for o in since_hour] == ["recent"]
        assert [o.id.value for o in since_day] == ["older", "recent"]

    @pytest.mark.asyncio
    async def test_list_unknown(self, uow_factory):
        filled = _make_order()
        filled.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        unknown = _make_order()
        unknown.mark_unknown(error_code="timeout", error_message=None, occurred_at=T0)

        async with uow_factory() as uow:
            for o in (filled, unknown):
                await uow.orders.save(o)
            await uow.commit()

        async with uow_factory() as uow:
            results = await uow.orders.list_unknown()
            await uow.commit()

        assert [r.id for r in results] == [unknown.id]


# Full lifecycle through multiple UoWs (what the use case will do)


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_pending_to_filled_across_three_uows(self, uow_factory):
        """Simulates the use-case pattern: one UoW per state transition."""
        pid = PositionId.generate()
        order = _make_order(position_id=pid)

        # UoW 1: PENDING
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        # UoW 2: SUBMITTED
        async with uow_factory() as uow:
            o = await uow.orders.get(order.id)
            assert o is not None
            o.mark_submitted(exchange_order_id="binance-555", occurred_at=T0 + timedelta(seconds=1))
            await uow.orders.save(o)
            await uow.commit()

        # UoW 3: FILLED
        async with uow_factory() as uow:
            o = await uow.orders.get(order.id)
            assert o is not None
            o.mark_filled(
                exchange_order_id="binance-555",
                fill_price=Price(Decimal("60001.25")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.usd("3.00"),
                occurred_at=T0 + timedelta(seconds=2),
            )
            await uow.orders.save(o)
            await uow.commit()

        # Read-back
        async with uow_factory() as uow:
            final = await uow.orders.get(order.id)
            await uow.commit()

        assert final is not None
        assert final.state is OrderState.FILLED
        assert final.exchange_order_id == "binance-555"
        assert final.fill_price == Price(Decimal("60001.25"))
        assert final.filled_quantity == Quantity(Decimal("0.1"))
        assert final.fees_paid == Money.usd("3.00")
        assert final.submitted_at == T0 + timedelta(seconds=1)
        assert final.filled_at == T0 + timedelta(seconds=2)
        assert final.position_id == pid

    @pytest.mark.asyncio
    async def test_unknown_to_filled_reconciliation(self, uow_factory):
        """Transport error then reconciliation."""
        order = _make_order()

        # UoW 1: PENDING
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.commit()

        # UoW 2: transport error -> UNKNOWN
        async with uow_factory() as uow:
            o = await uow.orders.get(order.id)
            assert o is not None
            o.mark_unknown(
                error_code="ReadTimeout",
                error_message="exchange API timed out after 5s",
                occurred_at=T0 + timedelta(seconds=5),
            )
            await uow.orders.save(o)
            await uow.commit()

        # UoW 3: reconciliation finds it was actually filled
        async with uow_factory() as uow:
            o = await uow.orders.get(order.id)
            assert o is not None
            o.mark_filled(
                exchange_order_id="binance-X",
                fill_price=Price(Decimal("60000")),
                filled_quantity=Quantity(Decimal("0.1")),
                fees_paid=Money.usd("2.50"),
                occurred_at=T0 + timedelta(seconds=60),
            )
            await uow.orders.save(o)
            await uow.commit()

        async with uow_factory() as uow:
            final = await uow.orders.get(order.id)
            await uow.commit()

        assert final is not None
        assert final.state is OrderState.FILLED
        # Error fields from UNKNOWN stage remain as a trail
        assert final.error_code == "ReadTimeout"


# client_order_id uniqueness


class TestUniqueness:
    @pytest.mark.asyncio
    async def test_duplicate_client_order_id_rejected(self, uow_factory):
        """Inserting two orders with the same client_order_id must fail."""
        from sqlalchemy.exc import IntegrityError

        oid1 = OrderId.generate()
        oid2 = OrderId.generate()
        coid = "same-client-order-id"

        order1 = Order.new_pending(
            id=oid1,
            client_order_id=coid,
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        order2 = Order.new_pending(
            id=oid2,
            client_order_id=coid,  # same - should collide
            leg_role=LegRole.OPEN_SHORT,
            exchange=Exchange("okx"),
            symbol=Symbol("BTCUSDT"),
            side=Side.SHORT,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )

        async with uow_factory() as uow:
            await uow.orders.save(order1)
            await uow.commit()

        # Second insert via merge has a different primary key; the UNIQUE
        # constraint on client_order_id should cause an error at commit time.
        with pytest.raises(IntegrityError):
            async with uow_factory() as uow:
                await uow.orders.save(order2)
                await uow.commit()
