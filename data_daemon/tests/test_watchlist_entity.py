"""Tests for the Watchlist domain entity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from data_daemon.domain.entities.watchlist import Watchlist


class TestAddPair:
    def test_adds_new_symbol(self) -> None:
        wl = Watchlist()
        wl.add_pair("BTCUSDT", "aster", "binance")
        assert "BTCUSDT" in wl.symbols
        assert wl.total_pairs == 1

    def test_adds_second_pair_to_same_symbol(self) -> None:
        wl = Watchlist()
        wl.add_pair("BTCUSDT", "aster", "binance")
        wl.add_pair("BTCUSDT", "lighter", "okx")
        assert wl.total_pairs == 2

    def test_updates_existing_pair_timestamp(self) -> None:
        wl = Watchlist()
        wl.add_pair("ETHUSDT", "aster", "okx")
        wl.add_pair("ETHUSDT", "aster", "okx")
        assert wl.total_pairs == 1  # not 2


class TestExpire:
    def test_removes_stale_entries(self) -> None:
        old = datetime.now(UTC) - timedelta(hours=100)
        wl = Watchlist(
            entries={"OLD": {"a:b": old}},
            ttl_hours=48,
        )
        expired = wl.expire()
        assert expired == 1
        assert "OLD" not in wl.symbols

    def test_keeps_fresh_entries(self) -> None:
        fresh = datetime.now(UTC)
        wl = Watchlist(
            entries={"FRESH": {"a:b": fresh}},
            ttl_hours=48,
        )
        assert wl.expire() == 0
        assert "FRESH" in wl.symbols

    def test_mixed_stale_and_fresh(self) -> None:
        old = datetime.now(UTC) - timedelta(hours=100)
        fresh = datetime.now(UTC)
        wl = Watchlist(
            entries={
                "SYM": {"stale:pair": old, "fresh:pair": fresh},
            },
            ttl_hours=48,
        )
        expired = wl.expire()
        assert expired == 1
        assert "SYM" in wl.symbols
        assert wl.total_pairs == 1


class TestEnrichmentPairs:
    def test_returns_all_triplets(self) -> None:
        now = datetime.now(UTC)
        wl = Watchlist(
            entries={
                "BTCUSDT": {"aster:binance": now},
                "ETHUSDT": {"lighter:okx": now},
            },
        )
        pairs = wl.enrichment_pairs()
        assert len(pairs) == 2
        symbols = {p.symbol for p in pairs}
        assert symbols == {"BTCUSDT", "ETHUSDT"}

    def test_enriched_exchanges(self) -> None:
        now = datetime.now(UTC)
        wl = Watchlist(
            entries={"BTC": {"aster:binance": now}},
        )
        exch = wl.enriched_exchanges()
        assert ("BTC", "aster") in exch
        assert ("BTC", "binance") in exch


class TestSerialization:
    def test_roundtrip(self) -> None:
        wl = Watchlist(ttl_hours=24)
        wl.add_pair("BTCUSDT", "aster", "binance")
        raw = wl.to_raw()

        wl2 = Watchlist.from_raw(raw, ttl_hours=24)
        assert wl2.symbols == wl.symbols
        assert wl2.total_pairs == wl.total_pairs

    def test_empty(self) -> None:
        wl = Watchlist()
        assert wl.is_empty()
        assert wl.to_raw() == {}
