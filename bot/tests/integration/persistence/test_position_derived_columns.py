"""Funding and fees are projections, and `save` must not own them."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.persistence.models.support import FundingLedgerEntryModel


T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def _open_position(symbol: str = "BANKUSDT") -> Position:
    pos = Position.new(
        symbol=Symbol(symbol),
        pair=ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("bitget"),
            dex_side=ExchangeKind.DEX,
        ),
    )
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("5758")),
            price=Price(Decimal("0.05765")),
        ),
        short_fill=LegFill(
            exchange="bitget",
            side=Side.SHORT,
            quantity=Quantity(-Decimal("5758")),
            price=Price(Decimal("0.05774")),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=T0,
    )
    pos.pull_events()
    return pos


async def _ledger_row(uow, position_id, exchange: str, amount: str) -> None:
    uow._session.add(
        FundingLedgerEntryModel(
            position_id=position_id.value,
            exchange=exchange,
            recorded_amount_usd=Decimal(amount),
            recorded_at=T0,
        )
    )
    await uow._session.flush()


@pytest.mark.asyncio
async def test_a_stale_save_no_longer_reverts_funding(uow_factory) -> None:
    # The exact live sequence: accrue, then let a second holder of the position
    # save its own (older) copy.
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await uow.commit()

    async with uow_factory() as uow:
        stale = await uow.positions.get(pos.id)  # snapshot with funding = 0
        await uow.commit()

    async with uow_factory() as uow:
        await _ledger_row(uow, pos.id, "aster", "6.684")
        await uow.positions.refresh_funding_from_ledger(pos.id)
        await uow.commit()

    async with uow_factory() as uow:
        await uow.positions.save(stale)  # the fee loop, saving its old copy
        await uow.commit()

    async with uow_factory() as uow:
        reloaded = await uow.positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.funding_received == Money(Decimal("6.684"))


@pytest.mark.asyncio
async def test_funding_is_the_sum_of_the_ledger_legs(uow_factory) -> None:
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await _ledger_row(uow, pos.id, "aster", "6.684")
        await _ledger_row(uow, pos.id, "bitget", "-6.215")
        total = await uow.positions.refresh_funding_from_ledger(pos.id)
        await uow.commit()

    assert total == Money(Decimal("0.469"))


@pytest.mark.asyncio
async def test_recomputing_funding_twice_changes_nothing(uow_factory) -> None:
    # Idempotence is the property that makes this immune to interleaving: every
    # writer computes the same answer from the same authority.
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await _ledger_row(uow, pos.id, "aster", "6.684")
        first = await uow.positions.refresh_funding_from_ledger(pos.id)
        second = await uow.positions.refresh_funding_from_ledger(pos.id)
        await uow.commit()

    assert first == second == Money(Decimal("6.684"))


@pytest.mark.asyncio
async def test_a_position_with_no_ledger_rows_reads_zero_not_null(uow_factory) -> None:
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        total = await uow.positions.refresh_funding_from_ledger(pos.id)
        await uow.commit()

    assert total == Money.zero()


@pytest.mark.asyncio
async def test_fees_add_in_place_rather_than_through_the_aggregate(uow_factory) -> None:
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await uow.commit()

    async with uow_factory() as uow:
        stale = await uow.positions.get(pos.id)
        await uow.commit()

    async with uow_factory() as uow:
        await uow.positions.add_fees(pos.id, Money(Decimal("0.5")))
        await uow.positions.add_fees(pos.id, Money(Decimal("0.413")))
        await uow.commit()

    async with uow_factory() as uow:
        await uow.positions.save(stale)  # must not roll the fees back
        await uow.commit()

    async with uow_factory() as uow:
        reloaded = await uow.positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.fees_paid == Money(Decimal("0.913"))


@pytest.mark.asyncio
async def test_adding_zero_fees_is_a_no_op(uow_factory) -> None:
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await uow.positions.add_fees(pos.id, Money.zero())
        await uow.commit()

    async with uow_factory() as uow:
        reloaded = await uow.positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.fees_paid == Money.zero()


@pytest.mark.asyncio
async def test_a_brand_new_row_keeps_the_values_the_object_carries(uow_factory) -> None:
    pos = _open_position()
    pos.record_fees(amount=Money(Decimal("0.42")), occurred_at=T0)
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        await uow.commit()

    async with uow_factory() as uow:
        reloaded = await uow.positions.get(pos.id)
        assert reloaded is not None
        assert reloaded.fees_paid == Money(Decimal("0.42"))


@pytest.mark.asyncio
async def test_fees_can_be_recomputed_from_the_orders_that_caused_them(uow_factory) -> None:
    # The reconcile loop's job: the orders are the authority, and the
    # position's total is corrected to match them however it drifted.
    from bot.domain.entities.order import Order
    from bot.domain.entities.order_types import LegRole
    from bot.domain.value_objects.symbol import Symbol as Sym

    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        for role, fee in ((LegRole.OPEN_LONG, "0.30"), (LegRole.OPEN_SHORT, "0.61")):
            order = Order.new_pending(
                leg_role=role,
                exchange=Exchange("aster"),
                symbol=Sym("BANKUSDT"),
                side=Side.LONG,
                order_type="market",
                quantity=Quantity(Decimal("5758")),
                limit_price=None,
                position_id=pos.id,
                created_at=T0,
            )
            order.mark_filled(
                exchange_order_id=f"x-{role.value}",
                fill_price=Price(Decimal("0.05765")),
                filled_quantity=Quantity(Decimal("5758")),
                fees_paid=Money(Decimal(fee)),
                occurred_at=T0,
            )
            await uow.orders.save(order)
        await uow.commit()

    async with uow_factory() as uow:
        total = await uow.positions.refresh_fees_from_orders(pos.id)
        await uow.commit()

    assert total == Money(Decimal("0.91"))


@pytest.mark.asyncio
async def test_recomputing_fees_with_no_orders_yields_zero(uow_factory) -> None:
    pos = _open_position()
    async with uow_factory() as uow:
        await uow.positions.save(pos)
        total = await uow.positions.refresh_fees_from_orders(pos.id)
        await uow.commit()

    assert total == Money.zero()
