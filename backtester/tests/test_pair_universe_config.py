from __future__ import annotations

from backtester.config import build_backtest_config


_RAW = {"trading_dex": ["aster"], "trading_cex": ["binance", "kucoin", "bybit"]}


def _pairs(raw: dict):
    return build_backtest_config(raw, days=1).exchange_pairs


def test_no_key_is_todays_universe() -> None:
    pairs = _pairs(dict(_RAW))
    assert len(pairs) == 2 * 1 * 3
    assert all(p.dex_side is not None for p in pairs)


def test_flag_adds_cex_cex_pairs() -> None:
    pairs = _pairs({**_RAW, "allow_cex_cex": True})
    cex_cex = [p for p in pairs if p.dex_side is None]
    assert {(p.long_exchange.name, p.short_exchange.name) for p in cex_cex} == {
        ("binance", "kucoin"),
        ("kucoin", "binance"),
        ("binance", "bybit"),
        ("bybit", "binance"),
        ("kucoin", "bybit"),
        ("bybit", "kucoin"),
    }


def test_allow_dex_dex_key_is_dead_and_stays_dead(_=None) -> None:
    raw = {"trading_dex": ["aster", "hyperliquid"], "trading_cex": ["binance"], "allow_dex_dex": True}
    pairs = _pairs(raw)
    assert not [p for p in pairs if {p.long_exchange.name, p.short_exchange.name} == {"aster", "hyperliquid"}]


def test_pure_cex_config_builds() -> None:
    pairs = _pairs({"trading_dex": [], "trading_cex": ["bybit", "kucoin"], "allow_cex_cex": True})
    assert len(pairs) == 2
    assert all(p.dex_side is None for p in pairs)


def test_partition_window_widens_start_by_the_engine_warmup() -> None:
    # The loader must never cut the window narrower than the history the engine
    # then asks for - the margin comes from the engine's own const.
    from datetime import UTC, datetime, timedelta

    from backtester.di import _partition_window
    from backtester.engine.simulator import RATE_WARMUP_DAYS

    start = datetime(2026, 7, 11, tzinfo=UTC)
    end = datetime(2026, 7, 25, tzinfo=UTC)
    widened = _partition_window((start, end))
    assert widened == (start - timedelta(days=RATE_WARMUP_DAYS + 1), end)
    assert _partition_window(None) is None
