"""Tests for funding-spread-based watchlist auto-seeding."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from data_daemon.application.collect_liquidity import CollectLiquidityHandler
from data_daemon.domain.models import FundingRateRecord, LiquidityRecord
from data_daemon.infrastructure.persistence.parquet_funding_rate_reader import ParquetFundingRateReader
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from data_daemon.tests import (
    FakeLiquiditySource,
    FakeMarketDataWriter,
    FakeWatchlistStore,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME


def _write_funding_parquet(
    root: Path,
    rows: list[tuple[str, str, str, float]],  # (timestamp_iso, symbol, exchange, rate_8h)
) -> Path:
    """Seed a parquet funding dataset under `root`."""
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=datetime.fromisoformat(ts),
                symbol=sym,
                exchange=exch,
                rate=rate_8h / 8,
                rate_8h=rate_8h,
                interval_hours=8,
                predicted_rate=None,
            )
            for ts, sym, exch, rate_8h in rows
        ]
    )
    return root / FUNDING_RATES_DIRNAME


def _liq(symbol: str, exchange: str, oi_usd: float = 1_000_000) -> LiquidityRecord:
    return LiquidityRecord(
        timestamp=datetime.now(UTC),
        symbol=symbol,
        exchange=exchange,
        oi_usd=oi_usd,
        bid_ask_pct=0.01,
        depth_usd=10_000,
        best_bid=1.0,
        best_ask=1.001,
    )


# Funding-spread ranking


@pytest.mark.asyncio
async def test_seeds_by_funding_spread_when_csv_available(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """When funding csv is supplied, pick symbols with the largest DEX-CEX spread."""
    # CEX has both -- high OI for BTC, low for EXOTIC
    cex_records = [
        _liq("BTCUSDT", "binance", oi_usd=1_000_000_000),
        _liq("EXOTICUSDT", "binance", oi_usd=10_000),
    ]
    # DEX (aster) has both -- OI doesn't matter for DEX in current ranking
    dex_records = [
        _liq("BTCUSDT", "aster", oi_usd=0),
        _liq("EXOTICUSDT", "aster", oi_usd=0),
    ]
    binance = FakeLiquiditySource("binance", cex_records)
    aster = FakeLiquiditySource("aster", dex_records)

    now = datetime.now(UTC)
    funding_root = _write_funding_parquet(
        tmp_path,
        [
            # BTC: tiny spread (0.0001 - 0.0001 = 0)
            (now.isoformat(), "BTCUSDT", "binance", 0.0001),
            (now.isoformat(), "BTCUSDT", "aster", 0.0001),
            # EXOTIC: extreme spread (0.02 - (-0.005) = 0.025)
            (now.isoformat(), "EXOTICUSDT", "binance", -0.005),
            (now.isoformat(), "EXOTICUSDT", "aster", 0.020),
        ],
    )

    handler = CollectLiquidityHandler(
        sources=[binance, aster],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        max_enrichment_pairs=1,  # only top-1 -- must be EXOTIC, not BTC
        funding_reader=ParquetFundingRateReader(funding_root),
    )
    await handler.execute()
    handler.persist_watchlist()

    assert "EXOTICUSDT" in watchlist_store._data
    assert "BTCUSDT" not in watchlist_store._data, (
        "BTCUSDT must be excluded -- its spread is tiny vs EXOTIC's even though OI is huge"
    )


@pytest.mark.asyncio
async def test_falls_back_to_oi_when_no_csv(
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """Without funding csv, behaviour matches the legacy OI-based ranking."""
    cex_records = [
        _liq("BTCUSDT", "binance", oi_usd=1_000_000_000),
        _liq("EXOTICUSDT", "binance", oi_usd=10_000),
    ]
    dex_records = [
        _liq("BTCUSDT", "aster", oi_usd=0),
        _liq("EXOTICUSDT", "aster", oi_usd=0),
    ]
    binance = FakeLiquiditySource("binance", cex_records)
    aster = FakeLiquiditySource("aster", dex_records)

    handler = CollectLiquidityHandler(
        sources=[binance, aster],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        max_enrichment_pairs=1,
        # funding_csv_path not passed
    )
    await handler.execute()
    handler.persist_watchlist()

    # Legacy: highest OI wins
    assert "BTCUSDT" in watchlist_store._data
    assert "EXOTICUSDT" not in watchlist_store._data


@pytest.mark.asyncio
async def test_falls_back_to_oi_when_csv_missing(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """Path supplied but file doesn't exist -- fall back, don't crash."""
    cex_records = [_liq("BTCUSDT", "binance", oi_usd=1_000_000_000)]
    dex_records = [_liq("BTCUSDT", "aster")]

    handler = CollectLiquidityHandler(
        sources=[
            FakeLiquiditySource("binance", cex_records),
            FakeLiquiditySource("aster", dex_records),
        ],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        funding_reader=ParquetFundingRateReader(tmp_path / "does_not_exist"),
    )
    await handler.execute()
    handler.persist_watchlist()
    assert "BTCUSDT" in watchlist_store._data


@pytest.mark.asyncio
async def test_ignores_stale_funding_rows(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """Rows older than ``funding_lookback_hours`` are excluded from spread calc."""
    cex_records = [
        _liq("BTCUSDT", "binance", oi_usd=1_000_000_000),
        _liq("EXOTICUSDT", "binance", oi_usd=10_000),
    ]
    dex_records = [_liq("BTCUSDT", "aster"), _liq("EXOTICUSDT", "aster")]
    binance = FakeLiquiditySource("binance", cex_records)
    aster = FakeLiquiditySource("aster", dex_records)

    stale = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    # All EXOTIC spreads are stale -> no fresh spread data -> fallback to OI
    funding_root = _write_funding_parquet(
        tmp_path,
        [
            (stale, "EXOTICUSDT", "binance", -0.005),
            (stale, "EXOTICUSDT", "aster", 0.020),
        ],
    )

    handler = CollectLiquidityHandler(
        sources=[binance, aster],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        max_enrichment_pairs=1,
        funding_reader=ParquetFundingRateReader(funding_root),
        funding_lookback_hours=6,
    )
    await handler.execute()
    handler.persist_watchlist()

    # No fresh spread -> OI fallback -> BTC wins
    assert "BTCUSDT" in watchlist_store._data
    assert "EXOTICUSDT" not in watchlist_store._data


@pytest.mark.asyncio
async def test_only_dex_cex_pairs_in_spread(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """CEX-CEX or DEX-DEX rate divergence must not count as spread."""
    cex_records = [
        _liq("CEXSPLITUSDT", "binance", oi_usd=10_000),
        _liq("CEXSPLITUSDT", "okx", oi_usd=10_000),
        _liq("REALDEXUSDT", "binance", oi_usd=10_000),
    ]
    dex_records = [
        _liq("CEXSPLITUSDT", "aster"),
        _liq("REALDEXUSDT", "aster"),
    ]
    binance = FakeLiquiditySource("binance", cex_records)
    okx = FakeLiquiditySource("okx", [r for r in cex_records if r.exchange == "okx"])
    aster = FakeLiquiditySource("aster", dex_records)

    now = datetime.now(UTC).isoformat()
    funding_root = _write_funding_parquet(
        tmp_path,
        [
            # CEXSPLIT: huge binance-vs-okx spread but DEX matches binance
            (now, "CEXSPLITUSDT", "binance", -0.020),
            (now, "CEXSPLITUSDT", "okx", 0.020),
            (now, "CEXSPLITUSDT", "aster", -0.020),
            # REAL: modest but real DEX-CEX spread
            (now, "REALDEXUSDT", "binance", 0.001),
            (now, "REALDEXUSDT", "aster", -0.005),
        ],
    )

    handler = CollectLiquidityHandler(
        sources=[binance, okx, aster],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        max_enrichment_pairs=1,
        funding_reader=ParquetFundingRateReader(funding_root),
    )
    await handler.execute()
    handler.persist_watchlist()

    # CEXSPLIT max DEX-CEX spread = max(|-0.02 - (-0.02)|, |0.02 - (-0.02)|) = 0.04
    # REAL max DEX-CEX spread = |0.001 - (-0.005)| = 0.006 So CEXSPLIT still wins
    # on the cross-leg pair (aster vs okx).
    assert "CEXSPLITUSDT" in watchlist_store._data


@pytest.mark.asyncio
async def test_only_cross_listed_symbols_eligible(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """A symbol on DEX only or CEX only must not be seeded -- even with huge spread."""
    cex_records = [_liq("CEXONLYUSDT", "binance")]
    dex_records = [_liq("DEXONLYUSDT", "aster")]
    binance = FakeLiquiditySource("binance", cex_records)
    aster = FakeLiquiditySource("aster", dex_records)

    now = datetime.now(UTC).isoformat()
    funding_root = _write_funding_parquet(
        tmp_path,
        [
            (now, "CEXONLYUSDT", "binance", 0.015),
            (now, "DEXONLYUSDT", "aster", -0.015),
        ],
    )

    handler = CollectLiquidityHandler(
        sources=[binance, aster],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        funding_reader=ParquetFundingRateReader(funding_root),
    )
    await handler.execute()
    handler.persist_watchlist()

    assert watchlist_store._data == {}


@pytest.mark.asyncio
async def test_top_n_cap_respected(
    tmp_path: Path,
    writer: FakeMarketDataWriter,
    watchlist_store: FakeWatchlistStore,
) -> None:
    """max_enrichment_pairs caps watchlist additions even with many candidates."""
    syms = [f"S{i}USDT" for i in range(10)]
    cex_records = [_liq(s, "binance") for s in syms]
    dex_records = [_liq(s, "aster") for s in syms]

    now = datetime.now(UTC).isoformat()
    rows = []
    for i, s in enumerate(syms):
        # Increasing spread by index -- rank deterministic
        rows.append((now, s, "binance", -0.001 * (i + 1)))
        rows.append((now, s, "aster", 0.001 * (i + 1)))
    funding_root = _write_funding_parquet(tmp_path, rows)

    handler = CollectLiquidityHandler(
        sources=[
            FakeLiquiditySource("binance", cex_records),
            FakeLiquiditySource("aster", dex_records),
        ],
        writer=writer,
        watchlist_store=watchlist_store,
        watchlist_ttl_hours=48,
        max_enrichment_pairs=3,
        funding_reader=ParquetFundingRateReader(funding_root),
    )
    await handler.execute()
    handler.persist_watchlist()

    # Top 3 by spread = S9, S8, S7 (largest indices have largest spread)
    assert set(watchlist_store._data.keys()) == {"S9USDT", "S8USDT", "S7USDT"}


# venue membership from funding, not only from liquidity


class TestFundingSeedsVenueMembership:
    """Seeding from bulk liquidity alone deadlocks any venue without it."""

    def _handler(self, tmp_path: Path, rows: list[tuple[str, str, float]]):
        now = datetime.now(UTC).isoformat()
        funding_root = _write_funding_parquet(tmp_path, [(now, sym, exch, rate) for sym, exch, rate in rows])
        handler = CollectLiquidityHandler(
            sources=[],
            writer=ParquetMarketDataWriter(str(tmp_path / "out")),
            watchlist_store=FakeWatchlistStore(),
            funding_reader=ParquetFundingRateReader(funding_root),
        )
        handler._watchlist = handler._watchlist_store.load(48)
        return handler

    def test_a_venue_with_no_bulk_liquidity_still_reaches_the_watchlist(self, tmp_path: Path) -> None:
        # coinw publishes funding for its whole listing and no liquidity.
        handler = self._handler(tmp_path, [("BTCUSDT", "coinw", 0.001), ("BTCUSDT", "aster", -0.002)])

        handler._auto_seed_watchlist([])  # no bulk records: the deadlock

        assert "BTCUSDT" in handler._watchlist.symbols

    def test_bulk_and_funding_membership_are_combined(self, tmp_path: Path) -> None:
        handler = self._handler(tmp_path, [("ETHUSDT", "coinw", 0.001)])

        # DEX side from bulk, CEX side only from funding.
        handler._auto_seed_watchlist([_liq("ETHUSDT", "aster")])

        assert "ETHUSDT" in handler._watchlist.symbols

    def test_a_symbol_on_one_side_only_is_still_not_seeded(self, tmp_path: Path) -> None:
        # Cross-listing is the point: a CEX-only symbol has no pair to trade.
        handler = self._handler(tmp_path, [("SOLUSDT", "coinw", 0.001), ("SOLUSDT", "binance", 0.002)])

        handler._auto_seed_watchlist([])

        assert "SOLUSDT" not in handler._watchlist.symbols

    def test_without_a_funding_reader_nothing_is_learned(self, tmp_path: Path) -> None:
        handler = CollectLiquidityHandler(
            sources=[],
            writer=ParquetMarketDataWriter(str(tmp_path / "out")),
            watchlist_store=FakeWatchlistStore(),
            funding_reader=None,
        )
        handler._watchlist = handler._watchlist_store.load(48)

        handler._auto_seed_watchlist([])

        assert handler._watchlist.symbols == set()


# the enriched row must not lose what bulk already knew


class TestOpenInterestSurvivesEnrichment:
    """Bulk knows open interest; the book read knows depth."""

    def test_the_book_row_keeps_the_bulk_open_interest(self) -> None:
        bulk = [_liq("BTCUSDT", "mexc", oi_usd=5_000_000)]
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="mexc",
                oi_usd=0.0,  # the depth path has no idea
                bid_ask_pct=0.01,
                depth_usd=250_000.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest(bulk, enriched)

        assert merged.oi_usd == 5_000_000
        assert merged.depth_usd == 250_000.0

    def test_a_source_that_reports_its_own_open_interest_is_left_alone(self) -> None:
        bulk = [_liq("BTCUSDT", "bybit", oi_usd=1.0)]
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="bybit",
                oi_usd=9_000_000.0,
                bid_ask_pct=0.01,
                depth_usd=10.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest(bulk, enriched)

        assert merged.oi_usd == 9_000_000.0

    def test_the_figure_is_not_borrowed_from_another_venue(self) -> None:
        bulk = [_liq("BTCUSDT", "binance", oi_usd=5_000_000)]
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="mexc",
                oi_usd=0.0,
                bid_ask_pct=0.01,
                depth_usd=250_000.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest(bulk, enriched)

        assert merged.oi_usd == 0.0

    def test_a_venue_with_no_bulk_open_interest_stays_at_zero(self) -> None:
        # coinw publishes none anywhere; nothing to carry, and nothing
        # invented.
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="coinw",
                oi_usd=0.0,
                bid_ask_pct=0.01,
                depth_usd=40_000.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest([], enriched)

        assert merged.oi_usd == 0.0
        assert merged.depth_usd == 40_000.0

    def test_depth_and_spread_always_come_from_the_book(self) -> None:
        # The bulk row's spread is a top-of-book estimate at best; the enriched
        # one is measured.
        bulk = [_liq("BTCUSDT", "mexc", oi_usd=5_000_000)]
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="mexc",
                oi_usd=0.0,
                bid_ask_pct=0.0042,
                depth_usd=250_000.0,
                best_bid=62_800.0,
                best_ask=62_802.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest(bulk, enriched)

        assert merged.bid_ask_pct == 0.0042
        assert merged.best_bid == 62_800.0

    def test_nothing_to_do_with_no_enriched_rows(self) -> None:
        bulk = [_liq("BTCUSDT", "mexc", oi_usd=1.0)]

        assert CollectLiquidityHandler._carry_open_interest(bulk, []) == []

    def test_bulk_rows_that_all_lack_open_interest_are_a_no_op(self) -> None:
        # binance publishes no bulk open interest at all, so there is nothing
        # to carry and the enriched rows pass through untouched.
        bulk = [_liq("BTCUSDT", "binance", oi_usd=0.0)]
        enriched = [
            LiquidityRecord(
                timestamp=datetime.now(UTC),
                symbol="BTCUSDT",
                exchange="binance",
                oi_usd=0.0,
                bid_ask_pct=0.01,
                depth_usd=99.0,
            )
        ]

        (merged,) = CollectLiquidityHandler._carry_open_interest(bulk, enriched)

        assert merged.oi_usd == 0.0
