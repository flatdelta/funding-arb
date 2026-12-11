"""Symbol and venue scoping in the parquet readers."""

from __future__ import annotations

from datetime import UTC, datetime

import polars as pl

from backtester.data.historical_data import HistoricalLiquidity, HistoricalPrices
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 8, 3, 12, tzinfo=UTC)
DAY = "2026-08-03"
WINDOW = (datetime(2026, 8, 3, tzinfo=UTC), datetime(2026, 8, 4, tzinfo=UTC))


def _write_prices(tmp_path, rows: list[tuple[str, str, float]]):
    part = tmp_path / f"dt={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "timestamp": [T0] * len(rows),
            "symbol": [r[0] for r in rows],
            "exchange": [r[1] for r in rows],
            "price": [r[2] for r in rows],
        }
    ).write_parquet(part / f"cycle_{DAY}.parquet")
    return tmp_path


def _write_liquidity(tmp_path, rows: list[tuple[str, str]]):
    part = tmp_path / f"dt={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "timestamp": [T0] * len(rows),
            "symbol": [r[0] for r in rows],
            "exchange": [r[1] for r in rows],
            "oi_usd": [5_000_000.0] * len(rows),
            "bid_ask_pct": [0.02] * len(rows),
            "depth_usd": [250_000.0] * len(rows),
            "best_bid": [100.0] * len(rows),
            "best_ask": [100.01] * len(rows),
            "depth_basis": ["book"] * len(rows),
        }
    ).write_parquet(part / f"cycle_{DAY}.parquet")
    return tmp_path


ROWS_P = [
    ("BTCUSDT", "binance", 100.0),
    ("BTCUSDT", "phemex", 101.0),
    ("DOGEUSDT", "binance", 0.2),
    ("DOGEUSDT", "phemex", 0.21),
]
ROWS_L = [(s, e) for s, e, _ in ROWS_P]


def _price(p: HistoricalPrices, symbol: str, exchange: str):
    return p.get_price(symbol=Symbol(symbol), exchange=Exchange(exchange), at=T0)


def _snap(liq: HistoricalLiquidity, symbol: str, exchange: str):
    return liq.snapshot_at(symbol=Symbol(symbol), exchange=Exchange(exchange), at=T0)


class TestPricesScoping:
    def test_unscoped_load_keeps_everything(self, tmp_path):
        prices = HistoricalPrices.from_parquet(_write_prices(tmp_path, ROWS_P), window=WINDOW)
        assert _price(prices, "BTCUSDT", "binance") is not None
        assert _price(prices, "DOGEUSDT", "phemex") is not None

    def test_venue_scoping_drops_the_other_venue(self, tmp_path):
        prices = HistoricalPrices.from_parquet(_write_prices(tmp_path, ROWS_P), window=WINDOW, exchanges=["binance"])
        assert _price(prices, "BTCUSDT", "binance") is not None
        assert _price(prices, "BTCUSDT", "phemex") is None

    def test_symbol_scoping_drops_the_other_symbol(self, tmp_path):
        prices = HistoricalPrices.from_parquet(_write_prices(tmp_path, ROWS_P), window=WINDOW, symbols=["BTCUSDT"])
        assert _price(prices, "BTCUSDT", "binance") is not None
        assert _price(prices, "DOGEUSDT", "binance") is None

    def test_both_axes_intersect(self, tmp_path):
        prices = HistoricalPrices.from_parquet(
            _write_prices(tmp_path, ROWS_P), window=WINDOW, symbols=["BTCUSDT"], exchanges=["phemex"]
        )
        assert _price(prices, "BTCUSDT", "phemex") is not None
        assert _price(prices, "BTCUSDT", "binance") is None
        assert _price(prices, "DOGEUSDT", "phemex") is None

    def test_empty_collection_means_no_restriction(self, tmp_path):
        """The CLI represents an absent `--symbols` whitelist as an empty frozenset; that must not be
        read as "keep nothing".
        """
        prices = HistoricalPrices.from_parquet(
            _write_prices(tmp_path, ROWS_P), window=WINDOW, symbols=frozenset(), exchanges=[]
        )
        assert _price(prices, "BTCUSDT", "binance") is not None
        assert _price(prices, "DOGEUSDT", "phemex") is not None


class TestLiquidityScoping:
    def test_venue_scoping_drops_the_other_venue(self, tmp_path):
        liq = HistoricalLiquidity.from_parquet(
            _write_liquidity(tmp_path, ROWS_L), window=WINDOW, exchanges=["binance"]
        )
        assert _snap(liq, "BTCUSDT", "binance") is not None
        assert _snap(liq, "BTCUSDT", "phemex") is None

    def test_symbol_scoping_drops_the_other_symbol(self, tmp_path):
        liq = HistoricalLiquidity.from_parquet(_write_liquidity(tmp_path, ROWS_L), window=WINDOW, symbols=["DOGEUSDT"])
        assert _snap(liq, "DOGEUSDT", "binance") is not None
        assert _snap(liq, "BTCUSDT", "binance") is None

    def test_scoped_out_rows_do_not_make_the_reader_look_empty(self, tmp_path):
        """`is_empty()` is what tells the gate "measured and empty" apart from "not measured at all"."""
        liq = HistoricalLiquidity.from_parquet(
            _write_liquidity(tmp_path, ROWS_L), window=WINDOW, exchanges=["binance"]
        )
        assert not liq.is_empty()

    def test_scoping_to_nothing_present_yields_an_empty_reader(self, tmp_path):
        liq = HistoricalLiquidity.from_parquet(_write_liquidity(tmp_path, ROWS_L), window=WINDOW, exchanges=["kucoin"])
        assert liq.is_empty()
