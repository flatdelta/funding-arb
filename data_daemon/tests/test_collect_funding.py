"""Tests for the funding rate collection command handler."""

from __future__ import annotations

import pytest

from data_daemon.application.collect_funding import CollectFundingRatesHandler
from data_daemon.tests import (
    FailingSource,
    FakeFundingSource,
    FakeMarketDataWriter,
    make_funding_record,
)


@pytest.mark.asyncio
async def test_collects_from_multiple_sources(writer: FakeMarketDataWriter) -> None:
    src_a = FakeFundingSource("binance", [make_funding_record(exchange="binance")])
    src_b = FakeFundingSource("okx", [make_funding_record(exchange="okx")])

    handler = CollectFundingRatesHandler([src_a, src_b], writer)
    written = await handler.execute()

    assert written == 2
    assert len(writer.funding) == 2
    assert {r.exchange for r in writer.funding} == {"binance", "okx"}


@pytest.mark.asyncio
async def test_empty_sources(writer: FakeMarketDataWriter) -> None:
    handler = CollectFundingRatesHandler([], writer)
    assert await handler.execute() == 0
    assert writer.funding == []


@pytest.mark.asyncio
async def test_one_source_fails_others_succeed(writer: FakeMarketDataWriter) -> None:
    good = FakeFundingSource("okx", [make_funding_record(exchange="okx")])
    bad = FailingSource("binance")

    handler = CollectFundingRatesHandler([good, bad], writer)
    written = await handler.execute()

    # Should still write the successful source
    assert written == 1
    assert writer.funding[0].exchange == "okx"


@pytest.mark.asyncio
async def test_all_sources_fail(writer: FakeMarketDataWriter) -> None:
    handler = CollectFundingRatesHandler([FailingSource(), FailingSource("x")], writer)
    assert await handler.execute() == 0


@pytest.mark.asyncio
async def test_source_called_once(writer: FakeMarketDataWriter) -> None:
    src = FakeFundingSource("aster", [make_funding_record(exchange="aster")])
    handler = CollectFundingRatesHandler([src], writer)
    await handler.execute()
    assert src.call_count == 1
