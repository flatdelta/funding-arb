"""A CEX-CEX position survives the DB round trip."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


T0 = datetime(2026, 8, 4, 12, 0, tzinfo=UTC)


def _open(pair: ExchangePair) -> Position:
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=pair)
    pos.open(
        long_fill=LegFill(
            exchange=pair.long_exchange.name, side=Side.LONG, quantity=Quantity(Decimal(1)), price=Price.of("100")
        ),
        short_fill=LegFill(
            exchange=pair.short_exchange.name, side=Side.SHORT, quantity=Quantity(Decimal(-1)), price=Price.of("100")
        ),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=T0,
    )
    pos.pull_events()
    return pos


class TestPairKindsRoundTrip:
    @pytest.mark.asyncio
    async def test_cex_cex_pair_round_trips_with_null_marker(self, uow_factory):
        pos = _open(ExchangePair(long_exchange=Exchange("bybit"), short_exchange=Exchange("kucoin"), dex_side=None))

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.pair == pos.pair
        assert loaded.pair.dex_side is None

    @pytest.mark.asyncio
    async def test_dex_cex_pair_still_writes_the_legacy_marker(self, uow_factory):
        pos = _open(
            ExchangePair(
                long_exchange=Exchange("aster"), short_exchange=Exchange("binance"), dex_side=ExchangeKind.DEX
            )
        )

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.pair.dex_side is ExchangeKind.DEX
