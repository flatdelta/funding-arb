"""Tests for the price collection command handler."""

from __future__ import annotations

import pytest

from data_daemon.application.collect_prices import CollectPricesHandler
from data_daemon.tests import (
    FailingSource,
    FakeMarketDataWriter,
    FakePriceSource,
    make_price_record,
)


@pytest.mark.asyncio
async def test_collects_prices(writer: FakeMarketDataWriter) -> None:
    src = FakePriceSource(
        "binance",
        [
            make_price_record(symbol="BTCUSDT"),
            make_price_record(symbol="ETHUSDT", price=3000),
        ],
    )
    handler = CollectPricesHandler([src], writer)
    written = await handler.execute()

    assert written == 2
    assert writer.prices[0].symbol == "BTCUSDT"
    assert writer.prices[1].price == 3000


@pytest.mark.asyncio
async def test_partial_failure(writer: FakeMarketDataWriter) -> None:
    good = FakePriceSource("okx", [make_price_record(exchange="okx")])
    bad = FailingSource()

    handler = CollectPricesHandler([good, bad], writer)
    assert await handler.execute() == 1
