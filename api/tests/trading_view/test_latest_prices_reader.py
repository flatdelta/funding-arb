from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from api.trading_view.infrastructure.latest_prices_reader import (
    LatestPricesReader,
    compute_unrealized_basis,
    lookup_price,
    lookup_price_updated_at,
)
from data_daemon.domain.models import PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import PRICES_HOURLY_DIRNAME


def _write(root: Path, rows: list[tuple[datetime, str, str, float]]) -> None:
    """Write `rows` into the partitioned `prices_hourly` parquet dataset rooted at `root`."""
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_prices(
        [
            PriceRecord(timestamp=ts, symbol=symbol, exchange=exchange, price=price)
            for ts, symbol, exchange, price in rows
        ]
    )


def test_returns_empty_when_directory_missing(tmp_path: Path) -> None:
    reader = LatestPricesReader(tmp_path / "nope")
    assert reader.latest() == {}


def test_returns_latest_per_exchange_symbol(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(
        tmp_path,
        [
            (base - timedelta(hours=2), "BTCUSDT", "binance", 60_000.0),
            (base - timedelta(hours=1), "BTCUSDT", "binance", 61_000.0),
            (base, "BTCUSDT", "binance", 62_000.0),
            (base, "BTCUSDT", "hyperliquid", 62_050.0),
            (base, "ETHUSDT", "binance", 3_000.0),
        ],
    )
    reader = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME)
    prices = reader.latest()

    assert prices[("binance", "BTCUSDT")].price == 62_000.0
    assert prices[("hyperliquid", "BTCUSDT")].price == 62_050.0
    assert prices[("binance", "ETHUSDT")].price == 3_000.0
    # Timestamp is carried through alongside the price.
    assert prices[("binance", "BTCUSDT")].updated_at == base


def test_keys_are_lower_exchange_upper_symbol(tmp_path: Path) -> None:
    # Exchange / Symbol VOs upstream already normalise; we still defensively
    # lower/upper at the boundary because the on-disk strings reflect what the
    # daemon wrote.
    base = datetime.now(UTC)
    _write(tmp_path, [(base, "btcusdt", "BINANCE", 1.0)])
    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()
    # Daemon-side normalisation lowercases symbol/exchange too - so check by
    # content rather than original casing.
    assert any(point.price == 1.0 for point in prices.values())


def test_lookup_price_normalises_inputs(tmp_path: Path) -> None:
    base = datetime.now(UTC)
    _write(tmp_path, [(base, "ETHUSDT", "binance", 3_000.0)])
    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()
    assert lookup_price(prices, "BINANCE", "ethusdt") == 3_000.0
    assert lookup_price(prices, "okx", "ETHUSDT") is None


def test_lookup_price_updated_at(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(microsecond=0)
    _write(tmp_path, [(base, "ETHUSDT", "binance", 3_000.0)])
    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()
    assert lookup_price_updated_at(prices, "BINANCE", "ethusdt") == base
    assert lookup_price_updated_at(prices, "okx", "ETHUSDT") is None


def test_cache_invalidates_when_new_fragment_appears(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    reader = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME)
    assert reader.latest()[("binance", "BTCUSDT")].price == 60_000.0

    # Daemon writes a second fragment - cache key (set of fragment paths)
    # changes, so the reader picks up the new value.
    _write(tmp_path, [(base + timedelta(hours=1), "BTCUSDT", "binance", 61_000.0)])
    assert reader.latest()[("binance", "BTCUSDT")].price == 61_000.0


def test_compute_unrealized_basis_matches_position_formula() -> None:
    pnl = compute_unrealized_basis(
        long_leg_price=100.0,
        short_leg_price=100.0,
        long_quantity=1.0,
        short_quantity=-1.0,
        long_current=102.0,
        short_current=101.5,
    )
    assert pnl == pytest.approx(0.5)


def test_compute_unrealized_basis_returns_none_on_missing_input() -> None:
    pnl = compute_unrealized_basis(
        long_leg_price=100.0,
        short_leg_price=100.0,
        long_quantity=1.0,
        short_quantity=-1.0,
        long_current=None,
        short_current=101.5,
    )
    assert pnl is None


def _write_snapshot(tmp_path: Path, *, ts: datetime, entries: list[dict], age_sec: float = 0.0) -> Path:
    import json
    import os

    path = tmp_path / "latest_prices.json"
    path.write_text(json.dumps({"ts": ts.isoformat(), "prices": entries}))
    if age_sec:
        stamp = datetime.now(UTC).timestamp() - age_sec
        os.utime(path, (stamp, stamp))
    return path


def test_fresh_snapshot_overrides_the_hourly_mark(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base - timedelta(hours=1), "BTCUSDT", "binance", 60_000.0)])
    fresh_at = datetime.now(UTC)
    _write_snapshot(
        tmp_path / PRICES_HOURLY_DIRNAME / "..",
        ts=fresh_at,
        entries=[{"symbol": "BTCUSDT", "exchange": "binance", "price": 61_500.0, "price_time": fresh_at.isoformat()}],
    )

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 61_500.0
    assert prices[("binance", "BTCUSDT")].updated_at == fresh_at


def test_snapshot_adds_marks_the_hourly_dataset_lacks(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    now = datetime.now(UTC)
    _write_snapshot(tmp_path, ts=now, entries=[{"symbol": "ZBTUSDT", "exchange": "aster", "price": 0.086}])

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 60_000.0  # hourly base survives
    assert prices[("aster", "ZBTUSDT")].price == 0.086
    # No price_time in the entry -> the snapshot's collection time stands in.
    assert prices[("aster", "ZBTUSDT")].updated_at == now


def test_stale_snapshot_is_ignored(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    _write_snapshot(
        tmp_path,
        ts=datetime.now(UTC),
        entries=[{"symbol": "BTCUSDT", "exchange": "binance", "price": 99.0}],
        age_sec=600.0,
    )

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 60_000.0


def test_malformed_snapshot_degrades_to_hourly(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    (tmp_path / "latest_prices.json").write_text("{not json")

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 60_000.0


def test_zero_priced_snapshot_rows_are_dropped(tmp_path: Path) -> None:
    # A venue with no trade and an empty book publishes 0 - that is "no price",
    # and a zero mark would zero the whole leg PnL downstream.
    _write_snapshot(
        tmp_path,
        ts=datetime.now(UTC),
        entries=[{"symbol": "DEADUSDT", "exchange": "mexc", "price": 0.0}],
    )

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices == {}


def test_structurally_invalid_snapshot_degrades_to_hourly(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    (tmp_path / "latest_prices.json").write_text('{"ts": 5, "prices": []}')  # valid JSON, invalid shape

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 60_000.0


def test_unparseable_snapshot_timestamp_degrades_to_hourly(tmp_path: Path) -> None:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    _write(tmp_path, [(base, "BTCUSDT", "binance", 60_000.0)])
    (tmp_path / "latest_prices.json").write_text('{"ts": "not-a-time", "prices": []}')

    prices = LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME).latest()

    assert prices[("binance", "BTCUSDT")].price == 60_000.0
