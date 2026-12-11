"""M7 OrderFill persistence integration tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.order import Order
from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import LegRole, OrderId
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


def _make_order_with_id(order_id: OrderId, *, symbol: str = "BTCUSDT") -> Order:
    return Order.new_pending(
        id=order_id,
        leg_role=LegRole.OPEN_LONG,
        exchange=Exchange("binance"),
        symbol=Symbol(symbol),
        side=Side.LONG,
        order_type="limit",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=None,
        client_order_id=str(uuid.uuid4()),
        created_at=T0,
    )


def _make_fill(
    *,
    order_id: OrderId,
    qty: str = "1",
    price: str = "100",
    fee_usd: str = "0.01",
    is_maker: bool = True,
    exchange_fill_id: str | None = None,
    filled_at: datetime = T0,
) -> OrderFill:
    return OrderFill(
        id=OrderFillId.new(),
        order_id=order_id,
        price=Decimal(price),
        qty=Decimal(qty),
        fee_usd=Decimal(fee_usd),
        fee_currency="USDT",
        is_maker=is_maker,
        exchange_fill_id=exchange_fill_id or f"ex-fill-{uuid.uuid4()}",
        filled_at=filled_at,
        created_at=T0,
    )


@pytest.mark.asyncio
class TestOrderFillRoundtrip:
    async def test_record_and_fetch_single_fill(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        fill = _make_fill(order_id=order_id, qty="0.05", price="60000.123456789012345678")

        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(fill)
            await uow.commit()

        async with uow_factory() as uow:
            fetched = await uow.order_fills.fetch_fills_for_order(order_id)

        assert len(fetched) == 1
        assert fetched[0].id == fill.id
        # Decimal precision preserved.
        assert fetched[0].price == Decimal("60000.123456789012345678")
        assert fetched[0].is_maker is True

    async def test_multiple_fills_ordered_by_filled_at(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        # Insert out of chronological order to ensure ordering is by filled_at
        # not insertion order.
        f3 = _make_fill(order_id=order_id, qty="3", filled_at=T0 + timedelta(seconds=2))
        f1 = _make_fill(order_id=order_id, qty="1", filled_at=T0)
        f2 = _make_fill(order_id=order_id, qty="2", filled_at=T0 + timedelta(seconds=1))

        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(f3)
            await uow.order_fills.record_fill(f1)
            await uow.order_fills.record_fill(f2)
            await uow.commit()

        async with uow_factory() as uow:
            fetched = await uow.order_fills.fetch_fills_for_order(order_id)

        assert [f.qty for f in fetched] == [Decimal(1), Decimal(2), Decimal(3)]


@pytest.mark.asyncio
class TestRecordFillIdempotency:
    async def test_duplicate_exchange_fill_id_is_noop(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        fill_id = "duplicate-id"
        f1 = _make_fill(order_id=order_id, exchange_fill_id=fill_id)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(f1)
            await uow.commit()

        # Second attempt with same exchange_fill_id (new OrderFillId).
        f2 = _make_fill(order_id=order_id, exchange_fill_id=fill_id, qty="999")
        async with uow_factory() as uow:
            await uow.order_fills.record_fill(f2)
            await uow.commit()

        async with uow_factory() as uow:
            fetched = await uow.order_fills.fetch_fills_for_order(order_id)
        # First insert wins; second is a no-op.
        assert len(fetched) == 1
        assert fetched[0].qty == Decimal(1)

    async def test_different_orders_can_share_exchange_fill_id(self, uow_factory) -> None:
        # Idempotency is per (order_id, exchange_fill_id), not global.
        o1 = OrderId(str(uuid.uuid4()))
        o2 = OrderId(str(uuid.uuid4()))
        order1 = _make_order_with_id(o1)
        order2 = _make_order_with_id(o2)
        shared = "ex-share-1"
        async with uow_factory() as uow:
            await uow.orders.save(order1)
            await uow.orders.save(order2)
            await uow.order_fills.record_fill(_make_fill(order_id=o1, exchange_fill_id=shared))
            await uow.order_fills.record_fill(_make_fill(order_id=o2, exchange_fill_id=shared))
            await uow.commit()

        async with uow_factory() as uow:
            assert len(await uow.order_fills.fetch_fills_for_order(o1)) == 1
            assert len(await uow.order_fills.fetch_fills_for_order(o2)) == 1


@pytest.mark.asyncio
class TestAggregates:
    async def test_total_filled_quantity_sums_fills(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            for q in ("3", "4", "3"):
                await uow.order_fills.record_fill(_make_fill(order_id=order_id, qty=q))
            await uow.commit()

        async with uow_factory() as uow:
            total = await uow.order_fills.total_filled_quantity(order_id)
        assert total == Decimal(10)

    async def test_total_fees_sums_signed_including_rebate(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, fee_usd="0.10"))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, fee_usd="0.05"))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, fee_usd="-0.02"))
            await uow.commit()

        async with uow_factory() as uow:
            total = await uow.order_fills.total_fees(order_id)
        assert total == Decimal("0.13")

    async def test_maker_taker_breakdown(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, qty="4", is_maker=True))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, qty="3", is_maker=True))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, qty="3", is_maker=False))
            await uow.commit()

        async with uow_factory() as uow:
            maker, taker = await uow.order_fills.maker_taker_breakdown(order_id)
        assert maker == Decimal(7)
        assert taker == Decimal(3)

    async def test_aggregates_zero_when_no_fills(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        async with uow_factory() as uow:
            assert await uow.order_fills.total_filled_quantity(order_id) == Decimal(0)
            assert await uow.order_fills.total_fees(order_id) == Decimal(0)
            assert await uow.order_fills.maker_taker_breakdown(order_id) == (Decimal(0), Decimal(0))


@pytest.mark.asyncio
class TestFillsInWindow:
    async def test_returns_only_fills_in_window(self, uow_factory) -> None:
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        before = T0 - timedelta(hours=1)
        during = T0 + timedelta(minutes=30)
        after = T0 + timedelta(hours=2)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, filled_at=before))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, filled_at=during))
            await uow.order_fills.record_fill(_make_fill(order_id=order_id, filled_at=after))
            await uow.commit()

        # Window: [T0, T0 + 1h)
        async with uow_factory() as uow:
            window_fills = await uow.order_fills.fills_in_window(start=T0, end=T0 + timedelta(hours=1))
        assert len(window_fills) == 1
        assert window_fills[0].filled_at == during


@pytest.mark.asyncio
class TestMakerStatsSince:
    async def test_empty_window_returns_zeros(self, uow_factory) -> None:
        # No fills at all -> MakerExecutionStats with zeroes, n=0.
        async with uow_factory() as uow:
            stats = await uow.order_fills.maker_stats_since(T0)
        assert stats.fills_count == 0
        assert stats.maker_qty == Decimal(0)
        assert stats.taker_qty == Decimal(0)
        assert stats.capture_rate == Decimal(0)

    async def test_aggregates_mixed_maker_taker_fills(self, uow_factory) -> None:
        # 2 maker fills (0.4 + 0.3 = 0.7 qty) + 1 taker fill (0.3 qty) inside
        # the window; one pre-window maker fill that must not be counted.
        order_id = OrderId(str(uuid.uuid4()))
        order = _make_order_with_id(order_id)
        async with uow_factory() as uow:
            await uow.orders.save(order)
            await uow.order_fills.record_fill(
                _make_fill(
                    order_id=order_id,
                    qty="0.5",
                    fee_usd="-0.01",
                    is_maker=True,
                    filled_at=T0 - timedelta(hours=10),
                )
            )
            await uow.order_fills.record_fill(
                _make_fill(
                    order_id=order_id,
                    qty="0.4",
                    fee_usd="-0.02",
                    is_maker=True,
                    filled_at=T0 + timedelta(minutes=10),
                )
            )
            await uow.order_fills.record_fill(
                _make_fill(
                    order_id=order_id,
                    qty="0.3",
                    fee_usd="-0.01",
                    is_maker=True,
                    filled_at=T0 + timedelta(minutes=20),
                )
            )
            await uow.order_fills.record_fill(
                _make_fill(
                    order_id=order_id,
                    qty="0.3",
                    fee_usd="0.05",
                    is_maker=False,
                    filled_at=T0 + timedelta(minutes=30),
                )
            )
            await uow.commit()

        async with uow_factory() as uow:
            stats = await uow.order_fills.maker_stats_since(T0)

        assert stats.fills_count == 3
        assert stats.maker_qty == Decimal("0.7")
        assert stats.taker_qty == Decimal("0.3")
        assert stats.maker_fee_usd == Decimal("-0.03")
        assert stats.taker_fee_usd == Decimal("0.05")
        assert stats.capture_rate == Decimal("0.7") / Decimal("1.0")


@pytest.mark.asyncio
class TestForeignKeyCascade:
    async def test_orphan_fill_rejected(self, uow_factory) -> None:
        # FK enforced - fill must reference an existing order.
        from sqlalchemy.exc import IntegrityError

        order_id = OrderId(str(uuid.uuid4()))
        with pytest.raises(IntegrityError):
            async with uow_factory() as uow:
                await uow.order_fills.record_fill(_make_fill(order_id=order_id))
                await uow.commit()
