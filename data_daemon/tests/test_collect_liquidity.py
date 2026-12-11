"""Tests for the liquidity collection handler including watchlist enrichment."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from data_daemon.application.collect_liquidity import (
    CollectLiquidityHandler,
)
from data_daemon.application.error_counters import ErrorCounters
from data_daemon.domain.models import LiquidityRecord
from data_daemon.tests import (
    _TS,
    FakeLiquiditySource,
    FakeMarketDataWriter,
    FakeWatchlistStore,
    make_liquidity_record,
)


class _RaisingOrderbookSource(FakeLiquiditySource):
    """Bulk liquidity succeeds, but per-symbol orderbook enrichment raises."""

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        raise ConnectionError("orderbook 510 rate limited")


@pytest.fixture
def handler(
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> CollectLiquidityHandler:
    src = FakeLiquiditySource("binance", [make_liquidity_record()])
    return CollectLiquidityHandler(
        sources=[src],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
    )


@pytest.mark.asyncio
async def test_basic_collection(
    handler: CollectLiquidityHandler,
    writer: FakeMarketDataWriter,
) -> None:
    assert await handler.execute() == 1


@pytest.mark.asyncio
async def test_enrichment_deduplicates_bulk(
    writer: FakeMarketDataWriter,
) -> None:
    now = datetime.now(UTC)
    store = FakeWatchlistStore({"BTCUSDT": {"binance:binance": now}})
    enriched_record = LiquidityRecord(
        _TS,
        "BTCUSDT",
        "binance",
        oi_usd=0,
        bid_ask_pct=0.005,
        depth_usd=99_999,
        best_bid=49_999,
        best_ask=50_001,
    )
    src = FakeLiquiditySource(
        "binance",
        records=[make_liquidity_record()],
        orderbook=enriched_record,
    )
    handler = CollectLiquidityHandler(
        sources=[src],
        writer=writer,
        watchlist_store=store,
        watchlist_ttl_hours=48,
    )
    await handler.execute()
    assert any(r.depth_usd == 99_999 for r in writer.liquidity)


@pytest.mark.asyncio
async def test_orderbook_enrichment_failure_bumps_error_counters(
    writer: FakeMarketDataWriter,
) -> None:
    now = datetime.now(UTC)
    store = FakeWatchlistStore({"BTCUSDT": {"binance:binance": now}})
    src = _RaisingOrderbookSource("binance", records=[make_liquidity_record()])
    counters = ErrorCounters(["binance"])
    handler = CollectLiquidityHandler(
        sources=[src],
        writer=writer,
        watchlist_store=store,
        watchlist_ttl_hours=48,
        counters=counters,
    )

    await handler.execute()

    snap = counters.snapshot()
    assert sum(snap["binance"].values()) >= 1  # the failed orderbook was counted


@pytest.mark.asyncio
async def test_watchlist_expiry(
    writer: FakeMarketDataWriter,
) -> None:
    old = datetime.now(UTC) - timedelta(hours=100)
    fresh = datetime.now(UTC)
    store = FakeWatchlistStore(
        {
            "OLDUSDT": {"aster:binance": old},
            "FRESHUSDT": {"lighter:okx": fresh},
        }
    )
    handler = CollectLiquidityHandler(
        sources=[FakeLiquiditySource("binance", [])],
        writer=writer,
        watchlist_store=store,
        watchlist_ttl_hours=48,
    )
    await handler.execute()
    handler.persist_watchlist()
    assert "OLDUSDT" not in store._data
    assert "FRESHUSDT" in store._data


@pytest.mark.asyncio
async def test_update_watchlist(
    handler: CollectLiquidityHandler,
    watchlist_store: FakeWatchlistStore,
) -> None:
    await handler.execute()
    handler.update_watchlist("ETHUSDT", "aster", "okx")
    handler.persist_watchlist()
    assert "ETHUSDT" in watchlist_store._data


class TestRateBudget:
    """The bulk pass records the venue's counter for free, and the enrichment pass - the elastic phase
    - stands down past the reserve.
    """

    class _MeteredSource(FakeLiquiditySource):
        def __init__(self, name, records, used: str) -> None:
            super().__init__(name, records)
            self._used = used
            self.enrichment_calls = 0

        def last_response_headers(self) -> dict:
            return {"x-mbx-used-weight-1m": self._used}

        async def fetch_orderbook_depth(self, symbol, timestamp, depth_range_pct=1.0):
            self.enrichment_calls += 1
            return None

    @staticmethod
    def _handler(src, board):
        from datetime import UTC, datetime

        from data_daemon.application.collect_liquidity import CollectLiquidityHandler
        from data_daemon.tests import FakeMarketDataWriter, FakeWatchlistStore

        now = datetime.now(UTC)
        store = FakeWatchlistStore({"BTCUSDT": {f"{src.exchange_name}:{src.exchange_name}": now}})
        return CollectLiquidityHandler(
            sources=[src],
            writer=FakeMarketDataWriter(),
            watchlist_store=store,
            rate_budget=board,
        )

    async def test_the_bulk_pass_records_the_counter(self) -> None:
        from data_daemon.application.rate_budget import RateBudgetBoard

        src = self._MeteredSource("binance", [make_liquidity_record()], used="777")
        board = RateBudgetBoard()

        await self._handler(src, board).execute()

        snap = board.snapshot()
        assert snap is not None
        assert snap["binance"]["used"] == 777.0

    async def test_past_the_reserve_the_elastic_phase_stands_down(self) -> None:
        from data_daemon.application.rate_budget import RateBudgetBoard

        src = self._MeteredSource("binance", [make_liquidity_record()], used="1700")  # 71%
        board = RateBudgetBoard(reserve_pct=0.70)

        await self._handler(src, board).execute()

        assert src.enrichment_calls == 0

    async def test_a_source_without_headers_is_simply_unmetered(self) -> None:
        """Native sources have no ccxt client underneath; they record nothing and are never held."""
        from data_daemon.application.rate_budget import RateBudgetBoard

        src = FakeLiquiditySource("coinw", [make_liquidity_record()])
        board = RateBudgetBoard()

        await self._handler(src, board).execute()

        assert board.snapshot() is None

    async def test_under_the_reserve_enrichment_proceeds(self) -> None:
        from data_daemon.application.rate_budget import RateBudgetBoard

        src = self._MeteredSource("binance", [make_liquidity_record()], used="1104")  # the live peak
        board = RateBudgetBoard(reserve_pct=0.70)

        await self._handler(src, board).execute()

        assert src.enrichment_calls > 0
