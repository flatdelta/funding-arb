from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.value_objects.money import Money, Price, Quantity
from guardian.infrastructure.bot_adapters import Exchange, ExchangePosition, Symbol
from guardian.infrastructure.venues import GatewayPositionSource, leg_from_position


def _pos(qty: str, mark: str | None = "0.51") -> ExchangePosition:
    return ExchangePosition(
        exchange=Exchange("okx"),
        symbol=Symbol("RAVEUSDT"),
        quantity=Quantity(Decimal(qty)),
        entry_price=Price(Decimal("0.5")),
        mark_price=None if mark is None else Price(Decimal(mark)),
        unrealized_pnl=Money(Decimal(0)),
        leverage=Decimal(3),
        observed_at=datetime(2026, 9, 8, tzinfo=UTC),
    )


class _Gateway:
    def __init__(self, positions: list[ExchangePosition] | Exception) -> None:
        self._positions = positions

    async def fetch_positions(self) -> list[ExchangePosition]:
        if isinstance(self._positions, Exception):
            raise self._positions
        return self._positions


def test_leg_from_position_maps_units_and_prices() -> None:
    leg = leg_from_position(_pos("-659"))
    assert (leg.venue, leg.symbol, leg.qty) == ("okx", "RAVEUSDT", Decimal("-659"))
    assert leg.entry_price == Decimal("0.5") and leg.mark_price == Decimal("0.51")
    assert leg_from_position(_pos("1", None)).mark_price is None


async def test_read_maps_positions_and_drops_flats() -> None:
    source = GatewayPositionSource({"okx": _Gateway([_pos("-659"), _pos("0")])})  # type: ignore[dict-item]
    read = await source.read("okx")
    assert read.ok and [leg.qty for leg in read.legs] == [Decimal("-659")]


async def test_missing_gateway_is_unreadable_not_flat() -> None:
    read = await GatewayPositionSource({}).read("okx")
    assert not read.ok and read.error == "no gateway configured"


async def test_gateway_errors_propagate_to_the_use_case() -> None:
    source = GatewayPositionSource({"okx": _Gateway(ConnectionError("down"))})  # type: ignore[dict-item]
    with pytest.raises(ConnectionError):
        await source.read("okx")
