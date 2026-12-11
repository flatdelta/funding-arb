"""Tests for JSON watchlist store - format migration, TTL, persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pytest

from data_daemon.infrastructure.persistence.json_watchlist_store import (
    JsonWatchlistStore,
)


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "watchlist.json"


class TestLoad:
    def test_missing_file(self, store_path: Path) -> None:
        s = JsonWatchlistStore(str(store_path))
        wl = s.load(ttl_hours=48)
        assert wl.is_empty()

    def test_new_format(self, store_path: Path) -> None:
        now = datetime.now(UTC)
        store_path.write_bytes(
            orjson.dumps(
                {
                    "BTCUSDT": {"aster:binance": now.isoformat()},
                }
            )
        )
        wl = JsonWatchlistStore(str(store_path)).load(ttl_hours=48)
        assert "BTCUSDT" in wl.symbols

    def test_old_format_3_list(self, store_path: Path) -> None:
        now = datetime.now(UTC)
        store_path.write_bytes(
            orjson.dumps(
                {
                    "ETHUSDT": ["okx", "aster", now.isoformat()],
                }
            )
        )
        wl = JsonWatchlistStore(str(store_path)).load(ttl_hours=48)
        assert "ETHUSDT" in wl.symbols

    def test_flat_list_ignored(self, store_path: Path) -> None:
        store_path.write_bytes(orjson.dumps(["BTCUSDT"]))
        wl = JsonWatchlistStore(str(store_path)).load(ttl_hours=48)
        assert wl.is_empty()

    def test_expired_filtered(self, store_path: Path) -> None:
        old = (datetime.now(UTC) - timedelta(hours=100)).isoformat()
        fresh = datetime.now(UTC).isoformat()
        store_path.write_bytes(
            orjson.dumps(
                {
                    "OLD": {"a:b": old},
                    "FRESH": {"c:d": fresh},
                }
            )
        )
        wl = JsonWatchlistStore(str(store_path)).load(ttl_hours=48)
        assert "OLD" not in wl.symbols
        assert "FRESH" in wl.symbols


class TestSave:
    def test_roundtrip(self, store_path: Path) -> None:
        store = JsonWatchlistStore(str(store_path))
        wl = store.load(ttl_hours=48)
        wl.add_pair("BTCUSDT", "aster", "binance")
        store.save(wl)

        wl2 = store.load(ttl_hours=48)
        assert "BTCUSDT" in wl2.symbols

    def test_atomic_write(self, store_path: Path) -> None:
        store = JsonWatchlistStore(str(store_path))
        wl = store.load(ttl_hours=48)
        wl.add_pair("X", "a", "b")
        store.save(wl)
        assert store_path.exists()
        assert not store_path.with_suffix(".tmp").exists()
