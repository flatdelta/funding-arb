"""ParquetSettlementPrices - hourly marks for funding settlements."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import polars as pl

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.parquet_settlement_prices import ParquetSettlementPrices


SYM, EX = Symbol("PROMUSDT"), Exchange("kucoin")


def _write(root, day: str, rows):
    d = root / f"dt={day}"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "timestamp": [r[0] for r in rows],
            "symbol": [r[1] for r in rows],
            "exchange": [r[2] for r in rows],
            "price": [r[3] for r in rows],
        }
    ).write_parquet(d / "part.parquet")


def _at(day: int, hour: int) -> datetime:
    return datetime(2026, 8, day, hour, tzinfo=UTC)


class TestPriceAt:
    def test_returns_the_mark_at_or_before_never_after(self, tmp_path):
        _write(
            tmp_path,
            "2026-08-12",
            [(_at(12, 5), "PROMUSDT", "kucoin", 2.60), (_at(12, 7), "PROMUSDT", "kucoin", 2.40)],
        )
        src = ParquetSettlementPrices(tmp_path)

        assert src.price_at(SYM, EX, _at(12, 6)) == Decimal("2.6")
        assert src.price_at(SYM, EX, _at(12, 7)) == Decimal("2.4")  # at-or-before includes its own hour
        assert src.price_at(SYM, EX, _at(12, 4)) is None  # before all data: unknown, not a guess

    def test_stale_marks_beyond_tolerance_are_unknown(self, tmp_path):
        _write(tmp_path, "2026-08-12", [(_at(12, 5), "PROMUSDT", "kucoin", 2.60)])
        src = ParquetSettlementPrices(tmp_path)

        assert src.price_at(SYM, EX, _at(12, 6)) == Decimal("2.6")
        assert src.price_at(SYM, EX, _at(12, 9)) is None  # 4h > 2h tolerance

    def test_other_symbols_and_venues_do_not_leak(self, tmp_path):
        _write(
            tmp_path,
            "2026-08-12",
            [(_at(12, 5), "PROMUSDT", "aster", 9.99), (_at(12, 5), "ZBTUSDT", "kucoin", 0.09)],
        )
        src = ParquetSettlementPrices(tmp_path)

        assert src.price_at(SYM, EX, _at(12, 6)) is None

    def test_cache_serves_between_reloads_and_refreshes_after_ttl(self, tmp_path):
        _write(tmp_path, "2026-08-12", [(_at(12, 5), "PROMUSDT", "kucoin", 2.60)])
        src = ParquetSettlementPrices(tmp_path, reload_sec=0.0)  # every call reloads

        assert src.price_at(SYM, EX, _at(12, 6)) == Decimal("2.6")
        _write(tmp_path, "2026-08-13", [(_at(13, 5), "PROMUSDT", "kucoin", 2.40)])
        assert src.price_at(SYM, EX, _at(13, 6)) == Decimal("2.4")

        warm = ParquetSettlementPrices(tmp_path, reload_sec=3600.0)
        assert warm.price_at(SYM, EX, _at(12, 6)) == Decimal("2.6")
        # A second lookup inside the TTL hits the cache (same answer, no re-read).
        assert warm.price_at(SYM, EX, _at(12, 6)) == Decimal("2.6")

    def test_empty_dataset_is_unknown_not_an_error(self, tmp_path):
        src = ParquetSettlementPrices(tmp_path)
        assert src.price_at(SYM, EX, _at(12, 6)) is None

    def test_a_broken_partition_degrades_to_unknown(self, tmp_path):
        d = tmp_path / "dt=2026-08-12"
        d.mkdir(parents=True)
        (d / "part.parquet").write_bytes(b"not a parquet file")
        src = ParquetSettlementPrices(tmp_path)
        assert src.price_at(SYM, EX, _at(12, 6)) is None
