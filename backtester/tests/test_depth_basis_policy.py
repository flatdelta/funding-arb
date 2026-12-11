"""The depth_basis window policy: which measurement of depth a run is willing to be gated on."""

from __future__ import annotations

from datetime import UTC, datetime

import polars as pl
import pytest

from backtester.data.historical_data import BASIS_UNKNOWN, HistoricalLiquidity
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 8, 3, 12, tzinfo=UTC)


def _write(tmp_path, rows: list[tuple[str, str, float, str | None]], *, day: str = "2026-08-03"):
    """rows: (symbol, exchange, depth_usd, depth_basis) - oi and spread are held healthy so the tests
    isolate the depth column.
    """
    part = tmp_path / f"dt={day}"
    part.mkdir(parents=True, exist_ok=True)
    data = {
        "timestamp": [T0] * len(rows),
        "symbol": [r[0] for r in rows],
        "exchange": [r[1] for r in rows],
        "oi_usd": [5_000_000.0] * len(rows),
        "bid_ask_pct": [0.02] * len(rows),
        "depth_usd": [r[2] for r in rows],
        "best_bid": [100.0] * len(rows),
        "best_ask": [100.01] * len(rows),
    }
    bases = [r[3] for r in rows]
    if any(b is not None for b in bases):
        data["depth_basis"] = bases
    pl.DataFrame(data).write_parquet(part / f"cycle_{day}.parquet")
    return tmp_path


def _depth(liq: HistoricalLiquidity, symbol: str, exchange: str) -> float | None:
    snap = liq.snapshot_at(symbol=Symbol(symbol), exchange=Exchange(exchange), at=T0)
    return None if snap is None else snap[1]


class TestPolicyValidation:
    def test_unknown_basis_is_refused(self, tmp_path) -> None:
        root = _write(tmp_path, [("BTCUSDT", "binance", 50_000.0, "book")])
        with pytest.raises(ValueError, match="which the liquidity dataset never"):
            HistoricalLiquidity.from_parquet(root, depth_basis={"books"})

    def test_empty_policy_is_refused(self, tmp_path) -> None:
        root = _write(tmp_path, [("BTCUSDT", "binance", 50_000.0, "book")])
        with pytest.raises(ValueError, match="accepts no measurement"):
            HistoricalLiquidity.from_parquet(root, depth_basis=set())

    def test_none_accepts_everything(self, tmp_path) -> None:
        root = _write(
            tmp_path,
            [("BTCUSDT", "binance", 50_000.0, "book"), ("ETHUSDT", "binance", 40_000.0, "rest")],
        )
        liq = HistoricalLiquidity.from_parquet(root, depth_basis=None)
        assert _depth(liq, "BTCUSDT", "binance") == 50_000.0
        assert _depth(liq, "ETHUSDT", "binance") == 40_000.0


class TestFiltering:
    def test_rejected_basis_loses_depth_and_keeps_the_rest(self, tmp_path) -> None:
        root = _write(
            tmp_path,
            [("BTCUSDT", "binance", 50_000.0, "book"), ("ETHUSDT", "binance", 40_000.0, "rest")],
        )
        with pytest.warns(UserWarning, match="kept depth on 1 rows, zeroed it on 1"):
            liq = HistoricalLiquidity.from_parquet(root, depth_basis={"book"})
        assert _depth(liq, "BTCUSDT", "binance") == 50_000.0
        # Depth is gone; OI and spread - which the basis question never touched
        # - survive, so the row still gates on what it can.
        snap = liq.snapshot_at(symbol=Symbol("ETHUSDT"), exchange=Exchange("binance"), at=T0)
        assert snap == (5_000_000.0, 0.0, 0.02, "")

    def test_null_and_empty_basis_both_read_as_unknown(self, tmp_path) -> None:
        # An untagged fragment (no column at all) and an explicit "" mean
        # different things on disk and the same thing to a reader.
        _write(tmp_path, [("BTCUSDT", "binance", 50_000.0, None)], day="2026-07-01")
        _write(tmp_path, [("ETHUSDT", "binance", 40_000.0, "")], day="2026-08-03")
        # Both normalise to the same token, so asking for it keeps both and
        # there is nothing to warn about.
        with warnings_are_errors():
            liq = HistoricalLiquidity.from_parquet(tmp_path, depth_basis={BASIS_UNKNOWN})
        assert _depth(liq, "BTCUSDT", "binance") == 50_000.0
        assert _depth(liq, "ETHUSDT", "binance") == 40_000.0
        # ...and asking for "book" drops both, which is the refusal.
        with pytest.raises(ValueError, match=r"present: unknown=2"):
            HistoricalLiquidity.from_parquet(tmp_path, depth_basis={"book"})

    def test_no_warning_when_nothing_is_dropped(self, tmp_path) -> None:
        root = _write(tmp_path, [("BTCUSDT", "binance", 50_000.0, "book")])
        with warnings_are_errors():
            liq = HistoricalLiquidity.from_parquet(root, depth_basis={"book"})
        assert _depth(liq, "BTCUSDT", "binance") == 50_000.0

    def test_zero_depth_rows_do_not_count_as_dropped(self, tmp_path) -> None:
        # A row with no depth at all has no basis to disagree with; it must not
        # inflate the "zeroed" count or trip the refusal.
        root = _write(
            tmp_path,
            [("BTCUSDT", "binance", 50_000.0, "book"), ("ETHUSDT", "binance", 0.0, "")],
        )
        with warnings_are_errors():
            HistoricalLiquidity.from_parquet(root, depth_basis={"book"})


class TestRefusesToSilentlyDisableTheGate:
    """The property this item exists for."""

    def test_policy_matching_no_depth_raises(self, tmp_path) -> None:
        root = _write(
            tmp_path,
            [("BTCUSDT", "binance", 50_000.0, None), ("ETHUSDT", "binance", 40_000.0, None)],
        )
        with pytest.raises(ValueError, match="matches no depth in this window"):
            HistoricalLiquidity.from_parquet(root, depth_basis={"book"})

    def test_message_names_what_the_window_actually_holds(self, tmp_path) -> None:
        root = _write(tmp_path, [("BTCUSDT", "binance", 50_000.0, "rest")])
        with pytest.raises(ValueError, match=r"present: rest=1"):
            HistoricalLiquidity.from_parquet(root, depth_basis={"book"})

    def test_window_with_no_depth_at_all_is_not_an_error(self, tmp_path) -> None:
        # Nothing was dropped because there was nothing to drop.
        root = _write(tmp_path, [("BTCUSDT", "binance", 0.0, None)])
        liq = HistoricalLiquidity.from_parquet(root, depth_basis={"book"})
        assert _depth(liq, "BTCUSDT", "binance") == 0.0


class TestMixedWindowWarning:
    """With no policy asked for, the loader still says what it holds."""

    def test_mixed_window_warns_with_counts(self, tmp_path) -> None:
        _write(tmp_path, [("BTCUSDT", "binance", 87e9, None)], day="2026-07-01")
        _write(tmp_path, [("BTCUSDT", "okx", 9e6, "book")], day="2026-08-03")
        with pytest.warns(UserWarning, match=r"mixes depth bases \(book=1, unknown=1\)"):
            HistoricalLiquidity.from_parquet(tmp_path)

    def test_single_basis_window_is_quiet(self, tmp_path) -> None:
        root = _write(
            tmp_path,
            [("BTCUSDT", "binance", 50_000.0, "book"), ("ETHUSDT", "okx", 40_000.0, "book")],
        )
        with warnings_are_errors():
            HistoricalLiquidity.from_parquet(root)


def warnings_are_errors():
    """Context manager turning UserWarning into a failure - 'no warning' is an assertion here, not an
    absence of one.
    """
    import warnings as _w
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        with _w.catch_warnings():
            _w.simplefilter("error", UserWarning)
            yield

    return _ctx()
