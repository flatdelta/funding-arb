"""Stale-leg flags: liquidity reader + mark_suspect + wiring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_position
from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
from api.trading_view.infrastructure.latest_liquidity_reader import (
    LatestLiquidityReader,
    LiquidityPoint,
    lookup_liquidity,
    mark_suspect,
)
from api.trading_view.infrastructure.positions_reader import PositionsReader
from data_daemon.domain.models import LiquidityRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.market_data_schema import LIQUIDITY_DIRNAME


_NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


def _point(
    depth: float = 50_000.0,
    spread: float | None = 0.05,
    basis: str | None = "book",
) -> LiquidityPoint:
    return LiquidityPoint(depth_usd=depth, bid_ask_pct=spread, depth_basis=basis, updated_at=_NOW)


def _write(root: Path, rows: list[LiquidityRecord]) -> None:
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_liquidity(rows)


def _record(
    symbol: str,
    exchange: str,
    *,
    ts: datetime = _NOW,
    depth: float = 10_000.0,
    spread: float = 0.05,
    basis: str = "book",
) -> LiquidityRecord:
    return LiquidityRecord(
        timestamp=ts,
        symbol=symbol,
        exchange=exchange,
        oi_usd=0.0,
        bid_ask_pct=spread,
        depth_usd=depth,
        depth_basis=basis,  # type: ignore[arg-type]
    )


# mark_suspect: the two-zeros verdict table


def test_no_liquidity_row_is_unknown_not_false() -> None:
    assert mark_suspect(None) == (None, None)


def test_measured_empty_book_is_suspect() -> None:
    # SPCX-class: the book was read and holds nothing - the mark echoes nothing.
    assert mark_suspect(_point(depth=0.0, basis="book")) == (True, "empty_book")


def test_unmeasured_zero_is_unknown() -> None:
    assert mark_suspect(_point(depth=0.0, spread=None, basis=None)) == (None, None)
    assert mark_suspect(_point(depth=0.0, basis="")) == (None, None)


def test_wide_spread_is_suspect() -> None:
    # SPCX read 8.25%; DAMUSDT's dead book sat at 2.2%.
    assert mark_suspect(_point(spread=8.25)) == (True, "wide_spread")
    assert mark_suspect(_point(spread=2.0)) == (True, "wide_spread")


def test_healthy_book_is_false() -> None:
    assert mark_suspect(_point(depth=50_000.0, spread=0.05)) == (False, None)
    # Measured depth with no spread number: alive book, nothing to flag.
    assert mark_suspect(_point(spread=None)) == (False, None)


# LatestLiquidityReader over a real parquet dataset


def test_reader_missing_directory_is_empty(tmp_path: Path) -> None:
    assert LatestLiquidityReader(tmp_path / "nope").latest() == {}


def test_reader_picks_latest_row_per_key(tmp_path: Path) -> None:
    _write(
        tmp_path,
        [
            _record("SPCXUSDT", "htx", ts=_NOW - timedelta(hours=2), depth=9_000.0, spread=0.005),
            _record("SPCXUSDT", "htx", ts=_NOW, depth=0.0, spread=8.25),
            _record("SPCXUSDT", "aster", ts=_NOW, depth=12_000.0, spread=0.04),
        ],
    )
    points = LatestLiquidityReader(tmp_path / LIQUIDITY_DIRNAME).latest()

    htx = lookup_liquidity(points, "HTX", "spcxusdt")  # lookup normalises case
    assert htx is not None and htx.depth_usd == 0.0 and htx.bid_ask_pct == 8.25
    assert htx.updated_at == _NOW
    assert mark_suspect(htx) == (True, "empty_book")
    aster = lookup_liquidity(points, "aster", "SPCXUSDT")
    assert aster is not None and mark_suspect(aster) == (False, None)


def test_reader_cache_invalidates_on_new_fragment(tmp_path: Path) -> None:
    _write(tmp_path, [_record("BTCUSDT", "binance", depth=1.0)])
    reader = LatestLiquidityReader(tmp_path / LIQUIDITY_DIRNAME)
    first = reader.latest()
    assert lookup_liquidity(first, "binance", "BTCUSDT").depth_usd == 1.0  # type: ignore[union-attr]
    _write(tmp_path, [_record("BTCUSDT", "binance", ts=_NOW + timedelta(minutes=5), depth=2.0)])
    second = reader.latest()
    assert lookup_liquidity(second, "binance", "BTCUSDT").depth_usd == 2.0  # type: ignore[union-attr]


# PositionsReader wiring: per-leg flags land on the view


async def test_positions_reader_carries_book_flags(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path: Path,
) -> None:
    await insert_position(
        session_factory,
        id="p-spcx",
        symbol="SPCXUSDT",
        state="open",
        long_exchange="aster",
        short_exchange="htx",
    )
    _write(
        tmp_path,
        [
            _record("SPCXUSDT", "aster", depth=12_000.0, spread=0.04),
            _record("SPCXUSDT", "htx", depth=0.0, spread=8.25),
        ],
    )
    reader = PositionsReader(
        engine_registry,
        DexVenuesRegistry({}),
        latest_liquidity=LatestLiquidityReader(tmp_path / LIQUIDITY_DIRNAME),
    )

    (view,) = await reader.list_open(TEST_MODE)
    assert view.long_mark_suspect is False and view.long_mark_suspect_reason is None
    assert view.short_mark_suspect is True and view.short_mark_suspect_reason == "empty_book"
    assert view.short_book_depth_usd == 0.0
    assert view.short_book_spread_pct == 8.25
    assert view.short_book_checked_at == _NOW


async def test_positions_reader_without_liquidity_reader_is_all_unknown(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    await insert_position(
        session_factory,
        id="p-plain",
        symbol="BTCUSDT",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    reader = PositionsReader(engine_registry, DexVenuesRegistry({}))
    (view,) = await reader.list_open(TEST_MODE)
    assert view.long_mark_suspect is None and view.short_mark_suspect is None
    assert view.long_book_depth_usd is None and view.short_book_checked_at is None


# Endpoint: the fields exist on the wire


async def test_open_positions_response_carries_book_fields(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await insert_position(
        session_factory,
        id="p-wire",
        symbol="BTCUSDT",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    resp = trading_client.get(f"/api/v1/bots/{TEST_MODE}/positions/open", headers=auth_headers)
    assert resp.status_code == 200
    (item,) = resp.json()["items"]
    # Presence-only: the app's liquidity path may or may not hold data on this
    # machine; the contract is that every field is on the wire and the verdict
    # is bool-or-null.
    for leg in ("long", "short"):
        assert f"{leg}_book_depth_usd" in item
        assert f"{leg}_book_spread_pct" in item
        assert f"{leg}_book_checked_at" in item
        assert item[f"{leg}_mark_suspect"] in (True, False, None)
        assert f"{leg}_mark_suspect_reason" in item
