"""Dry_run keeps books, so a starved venue can refuse."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.venue_capital import VenueCash
from bot.application.services.simulated_venue_capital import SimulatedVenueCapital
from bot.domain.value_objects.symbol import Exchange


AT = datetime(2026, 9, 13, tzinfo=UTC)
EPOCH = datetime(2026, 9, 1, tzinfo=UTC)


class _Reader:
    def __init__(self, rows: dict[str, VenueCash]) -> None:
        self.rows = rows
        self.reads = 0

    async def per_venue(self, since: datetime) -> dict[str, VenueCash]:
        self.reads += 1
        self.since = since
        return self.rows


def _capital(rows: dict[str, VenueCash], **kwargs) -> tuple[SimulatedVenueCapital, _Reader]:
    reader = _Reader(rows)
    return SimulatedVenueCapital(reader=reader, seeds={"aster": Decimal(1560)}, epoch=EPOCH, **kwargs), reader


@pytest.mark.asyncio
async def test_seed_plus_what_its_own_legs_did() -> None:
    capital, _ = _capital(
        {"aster": VenueCash(realised_basis=Decimal("-12.50"), funding=Decimal("30.00"), fees=Decimal("4.50"))}
    )

    balance = await capital.balance(Exchange("aster"), at=AT)

    assert balance.total_equity.amount == Decimal("1573.00")  # 1560 - 12.50 + 30 - 4.50
    assert balance.free_margin.amount == Decimal("1573.00")


@pytest.mark.asyncio
async def test_open_legs_hold_margin_away_from_free() -> None:
    capital, _ = _capital({"aster": VenueCash(used_margin=Decimal(1200))})

    balance = await capital.balance(Exchange("aster"), at=AT)

    assert balance.used_margin.amount == Decimal(1200)
    assert balance.free_margin.amount == Decimal(360)  # 1560 - 1200 -> one leg left


@pytest.mark.asyncio
async def test_a_venue_with_no_seed_starts_empty_not_rich() -> None:
    capital, _ = _capital({})

    assert (await capital.balance(Exchange("mexc"), at=AT)).free_margin.amount == Decimal(0)


@pytest.mark.asyncio
async def test_a_drawn_down_venue_reports_negative_free_not_zero() -> None:
    capital, _ = _capital({"aster": VenueCash(realised_basis=Decimal(-1000), used_margin=Decimal(700))})

    balance = await capital.balance(Exchange("aster"), at=AT)

    assert balance.free_margin.amount == Decimal(-140)  # 1560 - 1000 - 700


class _Transfers:
    """The movement rows, in memory for the test."""

    def __init__(self, adjustments: dict[str, Decimal]) -> None:
        self.adjustments = adjustments
        self.settled_at: datetime | None = None

    async def record(self, transfer) -> bool:  # pragma: no cover - not used here
        return True

    async def settle_due(self, at: datetime) -> int:
        self.settled_at = at
        return 0

    async def net_adjustments(self, at: datetime, since: datetime | None = None) -> dict[str, Decimal]:
        self.since = since
        return self.adjustments


@pytest.mark.asyncio
async def test_movements_are_counted_from_the_seed_moment() -> None:
    """The books ask the store for movements SINCE the epoch: a transfer planned before the seed moment
    is already inside the seed.
    """
    transfers = _Transfers({})
    capital = SimulatedVenueCapital(reader=_Reader({}), seeds={}, epoch=EPOCH, transfers=transfers)

    await capital.balance(Exchange("kucoin"), at=EPOCH + timedelta(hours=1))

    assert transfers.since == EPOCH


@pytest.mark.asyncio
async def test_a_settled_transfer_moves_both_ends() -> None:
    transfers = _Transfers({"kucoin": Decimal(360), "binance": Decimal("-361.50")})
    capital = SimulatedVenueCapital(reader=_Reader({}), seeds={}, epoch=EPOCH, transfers=transfers)

    assert (await capital.balance(Exchange("kucoin"), at=AT)).total_equity.amount == Decimal(360)
    # The source is out the whole amount it sent, lane fee included.
    assert (await capital.balance(Exchange("binance"), at=AT)).total_equity.amount == Decimal("-361.50")


@pytest.mark.asyncio
async def test_arrivals_are_settled_before_a_balance_is_read() -> None:
    transfers = _Transfers({})
    capital = SimulatedVenueCapital(reader=_Reader({}), seeds={}, epoch=EPOCH, transfers=transfers)

    await capital.balance(Exchange("kucoin"), at=AT)

    assert transfers.settled_at == AT


@pytest.mark.asyncio
async def test_one_tick_costs_one_read() -> None:
    capital, reader = _capital({"aster": VenueCash()}, ttl_seconds=60.0)

    for _ in range(5):
        await capital.balance(Exchange("aster"), at=AT)

    assert reader.reads == 1


@pytest.mark.asyncio
async def test_cash_is_counted_from_the_seed_moment_not_from_the_dawn_of_the_db() -> None:
    capital, reader = _capital({"aster": VenueCash()})

    await capital.balance(Exchange("aster"), at=AT)

    assert reader.since == EPOCH
