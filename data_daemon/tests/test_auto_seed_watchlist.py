"""Tests for auto-seed watchlist and enrichment OI in liquidity collection."""

from __future__ import annotations

import pytest

from data_daemon.application.collect_liquidity import CollectLiquidityHandler
from data_daemon.domain.models import LiquidityRecord
from data_daemon.tests import (
    _TS,
    FakeLiquiditySource,
    FakeMarketDataWriter,
    FakeWatchlistStore,
)


# Helpers


def _lr(
    symbol: str,
    exchange: str,
    oi_usd: float = 0.0,
    bid: float = 0.0,
    ask: float = 0.0,
) -> LiquidityRecord:
    """Shorthand for building a LiquidityRecord."""
    return LiquidityRecord(
        timestamp=_TS,
        symbol=symbol,
        exchange=exchange,
        oi_usd=oi_usd,
        bid_ask_pct=0.01 if bid > 0 and ask > 0 else 0.0,
        depth_usd=0.0,
        best_bid=bid,
        best_ask=ask,
    )


# Auto-seed watchlist


class TestAutoSeedWatchlist:
    """_auto_seed_watchlist: DEX & CEX -> ranked by OI -> top N."""

    @pytest.mark.asyncio
    async def test_seeds_cross_listed_symbols(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """Symbols on both DEX and CEX get added to watchlist."""
        dex_src = FakeLiquiditySource(
            "aster",
            records=[
                _lr("ETHUSDT", "aster"),
                _lr("BTCUSDT", "aster"),
                _lr("DEXONLYUSDT", "aster"),
            ],
        )
        cex_src = FakeLiquiditySource(
            "binance",
            records=[
                _lr("ETHUSDT", "binance", oi_usd=5_000_000),
                _lr("BTCUSDT", "binance", oi_usd=50_000_000),
                _lr("CEXONLYUSDT", "binance", oi_usd=1_000_000),
            ],
        )
        handler = CollectLiquidityHandler(
            sources=[dex_src, cex_src],
            writer=writer,
            watchlist_store=watchlist_store,
        )

        await handler.execute()
        handler.persist_watchlist()

        data = watchlist_store._data
        assert "ETHUSDT" in data
        assert "BTCUSDT" in data
        # DEX-only and CEX-only should not be seeded
        assert "DEXONLYUSDT" not in data
        assert "CEXONLYUSDT" not in data

    @pytest.mark.asyncio
    async def test_ranks_by_cex_oi(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """max_enrichment_pairs limits to top N by CEX OI."""
        dex = FakeLiquiditySource(
            "aster",
            records=[
                _lr("LOWUSDT", "aster"),
                _lr("MIDUSDT", "aster"),
                _lr("HIGHUSDT", "aster"),
            ],
        )
        cex = FakeLiquiditySource(
            "binance",
            records=[
                _lr("LOWUSDT", "binance", oi_usd=100),
                _lr("MIDUSDT", "binance", oi_usd=50_000),
                _lr("HIGHUSDT", "binance", oi_usd=10_000_000),
            ],
        )
        handler = CollectLiquidityHandler(
            sources=[dex, cex],
            writer=writer,
            watchlist_store=watchlist_store,
            max_enrichment_pairs=2,
        )

        await handler.execute()
        handler.persist_watchlist()

        data = watchlist_store._data
        # Top 2 by OI: HIGH and MID
        assert "HIGHUSDT" in data
        assert "MIDUSDT" in data
        assert "LOWUSDT" not in data

    @pytest.mark.asyncio
    async def test_creates_all_dex_cex_combinations(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """Symbol on 2 DEXes and 2 CEXes -> 4 pairs."""
        dex1 = FakeLiquiditySource("aster", records=[_lr("ETHUSDT", "aster")])
        dex2 = FakeLiquiditySource("lighter", records=[_lr("ETHUSDT", "lighter")])
        cex1 = FakeLiquiditySource("binance", records=[_lr("ETHUSDT", "binance", oi_usd=1e6)])
        cex2 = FakeLiquiditySource("okx", records=[_lr("ETHUSDT", "okx", oi_usd=2e6)])
        handler = CollectLiquidityHandler(
            sources=[dex1, dex2, cex1, cex2],
            writer=writer,
            watchlist_store=watchlist_store,
        )

        await handler.execute()
        handler.persist_watchlist()

        pairs = watchlist_store._data.get("ETHUSDT", {})
        assert "aster:binance" in pairs
        assert "aster:okx" in pairs
        assert "lighter:binance" in pairs
        assert "lighter:okx" in pairs

    @pytest.mark.asyncio
    async def test_persists_watchlist_after_seed(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        dex = FakeLiquiditySource("aster", records=[_lr("ETHUSDT", "aster")])
        cex = FakeLiquiditySource("binance", records=[_lr("ETHUSDT", "binance", oi_usd=1e6)])
        handler = CollectLiquidityHandler(
            sources=[dex, cex],
            writer=writer,
            watchlist_store=watchlist_store,
        )

        await handler.execute()

        assert watchlist_store.save_count >= 1

    @pytest.mark.asyncio
    async def test_no_dex_records_no_seed(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """No DEX sources -> no cross-listed symbols -> no seeding."""
        cex = FakeLiquiditySource("binance", records=[_lr("ETHUSDT", "binance", oi_usd=1e6)])
        handler = CollectLiquidityHandler(
            sources=[cex],
            writer=writer,
            watchlist_store=watchlist_store,
        )

        await handler.execute()
        handler.persist_watchlist()

        assert watchlist_store._data == {}

    @pytest.mark.asyncio
    async def test_repeated_tick_is_idempotent(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """Running execute() twice doesn't duplicate pairs."""
        dex = FakeLiquiditySource("aster", records=[_lr("ETHUSDT", "aster")])
        cex = FakeLiquiditySource("binance", records=[_lr("ETHUSDT", "binance", oi_usd=1e6)])
        handler = CollectLiquidityHandler(
            sources=[dex, cex],
            writer=writer,
            watchlist_store=watchlist_store,
        )

        await handler.execute()
        await handler.execute()
        handler.persist_watchlist()

        pairs = watchlist_store._data.get("ETHUSDT", {})
        assert len(pairs) == 1  # "aster:binance" - not duplicated

    @pytest.mark.asyncio
    async def test_zero_oi_still_seeds(
        self,
        writer: FakeMarketDataWriter,
        watchlist_store: FakeWatchlistStore,
    ) -> None:
        """Symbols with OI=0 on CEX still get seeded (ranked last)."""
        dex = FakeLiquiditySource("aster", records=[_lr("NEWUSDT", "aster")])
        cex = FakeLiquiditySource("binance", records=[_lr("NEWUSDT", "binance", oi_usd=0)])
        handler = CollectLiquidityHandler(
            sources=[dex, cex],
            writer=writer,
            watchlist_store=watchlist_store,
            max_enrichment_pairs=50,
        )

        await handler.execute()
        handler.persist_watchlist()

        assert "NEWUSDT" in watchlist_store._data
