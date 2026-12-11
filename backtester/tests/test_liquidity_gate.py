from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from backtester.data.historical_data import HistoricalLiquidity
from backtester.engine.liquidity_gate import passes_liquidity
from bot.domain.value_objects.symbol import Exchange, Symbol


# Standard live-config thresholds reused across cases.
_KW = {
    "min_oi_multiple": 100.0,
    "min_depth_ratio": 2.0,
    "max_bid_ask_pct": 0.3,
    "long_spread_hard_cap": 1.5,
    "short_spread_hard_cap": 0.5,
    "dataset_available": True,
}
_POS = 200.0
_HEALTHY = (5_000_000.0, 50_000.0, 0.02)


class TestPassesLiquidity:
    def test_no_dataset_passes(self) -> None:
        # A dead collector or a bad path must not halt every entry - the gate
        # is not an availability check.
        kw = {**_KW, "dataset_available": False}
        assert passes_liquidity(long_snapshot=None, short_snapshot=None, position_usd=_POS, **kw)

    def test_zero_position_passes(self) -> None:
        # A failing snapshot is irrelevant when position_usd <= 0.
        bad = (1.0, 1.0, 99.0)
        assert passes_liquidity(long_snapshot=bad, short_snapshot=bad, position_usd=0.0, **_KW)

    def test_healthy_pair_passes(self) -> None:
        assert passes_liquidity(long_snapshot=_HEALTHY, short_snapshot=_HEALTHY, position_usd=_POS, **_KW)

    def test_long_oi_below_minimum_fails(self) -> None:
        assert not passes_liquidity(
            long_snapshot=(19_000.0, 50_000.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_short_oi_below_minimum_fails(self) -> None:
        assert not passes_liquidity(
            long_snapshot=_HEALTHY, short_snapshot=(19_000.0, 50_000.0, 0.02), position_usd=_POS, **_KW
        )

    def test_zero_oi_skips_oi_check(self) -> None:
        # oi == 0 means "no OI data" (aster/binance) - with refuse_unmeasured
        # off the sub-check is skipped, so an otherwise healthy pair still
        # passes.
        assert passes_liquidity(long_snapshot=(0.0, 50_000.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW)

    def test_long_depth_below_ratio_fails(self) -> None:
        assert not passes_liquidity(
            long_snapshot=(5_000_000.0, 300.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_zero_depth_skips_depth_check(self) -> None:
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 0.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_long_spread_over_soft_cap_fails(self) -> None:
        # 0.4% > 0.3% max_bid_ask_pct, but under the 1.5% hard cap.
        assert not passes_liquidity(
            long_snapshot=(5_000_000.0, 50_000.0, 0.4), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_short_spread_over_soft_cap_fails(self) -> None:
        assert not passes_liquidity(
            long_snapshot=_HEALTHY, short_snapshot=(5_000_000.0, 50_000.0, 0.4), position_usd=_POS, **_KW
        )

    def test_long_spread_over_hard_cap_fails(self) -> None:
        assert not passes_liquidity(
            long_snapshot=(5_000_000.0, 50_000.0, 2.0), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_short_spread_over_hard_cap_fails(self) -> None:
        # short hard cap is 0.5; 0.6 trips it (0.6 also trips the 0.3 soft cap,
        # but the hard-cap branch is hit first).
        assert not passes_liquidity(
            long_snapshot=_HEALTHY, short_snapshot=(5_000_000.0, 50_000.0, 0.6), position_usd=_POS, **_KW
        )


class TestMissingLegIsNotAPass:
    def test_long_leg_missing_blocks(self) -> None:
        assert not passes_liquidity(long_snapshot=None, short_snapshot=_HEALTHY, position_usd=_POS, **_KW)

    def test_short_leg_missing_blocks(self) -> None:
        assert not passes_liquidity(long_snapshot=_HEALTHY, short_snapshot=None, position_usd=_POS, **_KW)

    def test_both_legs_missing_blocks_when_dataset_present(self) -> None:
        assert not passes_liquidity(long_snapshot=None, short_snapshot=None, position_usd=_POS, **_KW)


class TestRefuseUnmeasured:
    """`refuse_unmeasured` mirrors production's knob of the same name."""

    @pytest.mark.parametrize(
        "long_snap",
        [
            (0.0, 50_000.0, 0.02),  # no OI
            (5_000_000.0, 0.0, 0.02),  # no depth
            (5_000_000.0, 50_000.0, 0.0),  # no spread
        ],
    )
    def test_unmeasured_field_refused_when_on(self, long_snap) -> None:
        kw = {**_KW, "refuse_unmeasured": True}
        assert not passes_liquidity(long_snapshot=long_snap, short_snapshot=_HEALTHY, position_usd=_POS, **kw)
        # ...and the same pair passes with the knob off.
        assert passes_liquidity(long_snapshot=long_snap, short_snapshot=_HEALTHY, position_usd=_POS, **_KW)

    def test_fully_measured_pair_unaffected(self) -> None:
        kw = {**_KW, "refuse_unmeasured": True}
        assert passes_liquidity(long_snapshot=_HEALTHY, short_snapshot=_HEALTHY, position_usd=_POS, **kw)

    def test_disabled_threshold_does_not_make_a_field_unmeasured(self) -> None:
        kw = {**_KW, "refuse_unmeasured": True, "min_depth_ratio": 0.0}
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 0.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **kw
        )


class TestParityWithProductionChecker:
    """passes_liquidity must agree with ParquetLiquidityChecker._check - the bt gate is a faithful
    mirror so bt runs reproduce live gating.
    """

    @staticmethod
    def _prod_verdict(long_snap, short_snap, *, refuse_unmeasured: bool, seed_cache: bool = True) -> bool:
        from bot.infrastructure.liquidity.parquet_liquidity_checker import (
            LiquiditySnapshot,
            LiquidityThresholds,
            ParquetLiquidityChecker,
        )

        th = LiquidityThresholds(
            min_oi_multiple=_KW["min_oi_multiple"],
            min_depth_ratio=_KW["min_depth_ratio"],
            max_bid_ask_pct=_KW["max_bid_ask_pct"],
            long_spread_hard_cap=_KW["long_spread_hard_cap"],
            short_spread_hard_cap=_KW["short_spread_hard_cap"],
            refuse_unmeasured=refuse_unmeasured,
        )
        prod = ParquetLiquidityChecker("/nonexistent", th)
        for venue, snap in (("longex", long_snap), ("shortex", short_snap)):
            if snap is not None:
                prod._cache[("X", venue)] = LiquiditySnapshot(
                    symbol="X",
                    exchange=venue,
                    oi_usd=snap[0],
                    depth_usd=snap[1],
                    bid_ask_pct=snap[2],
                    best_bid=0.0,
                    best_ask=0.0,
                    depth_basis=snap[3] if len(snap) > 3 else "",
                )
        if seed_cache and not prod._cache:
            # Production tells "no dataset" from "no snapshot" by whether its
            # cache is empty; a third venue keeps it non-empty so the
            # both-missing case reaches the `missing` branch.
            prod._cache[("OTHER", "thirdex")] = LiquiditySnapshot(
                symbol="OTHER",
                exchange="thirdex",
                oi_usd=1.0,
                depth_usd=1.0,
                bid_ask_pct=0.01,
                best_bid=0.0,
                best_ask=0.0,
            )
        return prod._check(symbol="X", long_exchange="longex", short_exchange="shortex", position_usd=_POS).passed

    @pytest.mark.parametrize("refuse_unmeasured", [False, True])
    @pytest.mark.parametrize(
        "long_snap,short_snap",
        [
            (_HEALTHY, _HEALTHY),  # healthy
            ((19_000.0, 50_000.0, 0.02), _HEALTHY),  # long OI fail
            ((0.0, 50_000.0, 0.02), _HEALTHY),  # long OI unmeasured
            ((5_000_000.0, 300.0, 0.02), _HEALTHY),  # long depth fail
            ((5_000_000.0, 0.0, 0.02), _HEALTHY),  # long depth unmeasured
            (_HEALTHY, (5_000_000.0, 0.0, 0.02)),  # short depth unmeasured
            ((5_000_000.0, 50_000.0, 0.0), _HEALTHY),  # long spread unmeasured
            ((5_000_000.0, 50_000.0, 0.4), _HEALTHY),  # long spread soft fail
            (_HEALTHY, (5_000_000.0, 50_000.0, 0.6)),  # short spread hard fail
            ((5_000_000.0, 50_000.0, 2.0), _HEALTHY),  # long spread hard fail
            # A book that was READ and holds nothing.
            ((5_000_000.0, 0.0, 0.02, "book"), _HEALTHY),  # long depth measured empty
            (_HEALTHY, (5_000_000.0, 0.0, 0.02, "rest")),  # short depth measured empty
            ((5_000_000.0, 0.0, 0.02, ""), _HEALTHY),  # explicit empty basis == untagged
            ((5_000_000.0, 50_000.0, 0.02, "book"), _HEALTHY),  # tagged and healthy
            (None, _HEALTHY),  # long leg missing
            (_HEALTHY, None),  # short leg missing
            (None, None),  # both missing, dataset present
        ],
    )
    def test_predicate_matches_production_check(self, long_snap, short_snap, refuse_unmeasured) -> None:
        prod_passed = self._prod_verdict(long_snap, short_snap, refuse_unmeasured=refuse_unmeasured)
        bt_passed = passes_liquidity(
            long_snapshot=long_snap,
            short_snapshot=short_snap,
            position_usd=_POS,
            **{**_KW, "refuse_unmeasured": refuse_unmeasured},
        )
        assert bt_passed == prod_passed

    def test_empty_dataset_matches_production(self) -> None:
        from bot.infrastructure.liquidity.parquet_liquidity_checker import (
            LiquidityThresholds,
            ParquetLiquidityChecker,
        )

        prod = ParquetLiquidityChecker("/nonexistent", LiquidityThresholds())
        prod_passed = prod._check(
            symbol="X", long_exchange="longex", short_exchange="shortex", position_usd=_POS
        ).passed
        bt_passed = passes_liquidity(
            long_snapshot=None,
            short_snapshot=None,
            position_usd=_POS,
            **{**_KW, "dataset_available": False},
        )
        assert bt_passed == prod_passed is True


T0 = datetime(2026, 4, 1, tzinfo=UTC)


def _write_liquidity(tmp_path, rows: list[tuple]) -> str:
    """rows: (ts, symbol, exchange, oi_usd, bid_ask_pct, depth_usd) - the LiquidityRecord field order."""
    from data_daemon.domain.models import LiquidityRecord
    from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
    from shared.market_data_schema import LIQUIDITY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_liquidity(
        [
            LiquidityRecord(timestamp=ts, symbol=s, exchange=e, oi_usd=oi, bid_ask_pct=spr, depth_usd=dep)
            for ts, s, e, oi, spr, dep in rows
        ]
    )
    return str(tmp_path / LIQUIDITY_DIRNAME)


class TestDepthBasis:
    """A zero depth answers two different questions."""

    def test_a_read_book_with_nothing_in_it_is_a_depth_refusal(self) -> None:
        assert not passes_liquidity(
            long_snapshot=(5_000_000.0, 0.0, 0.02, "book"), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_an_untagged_zero_is_still_unmeasured(self) -> None:
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 0.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 0.0, 0.02, ""), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )

    def test_a_depth_number_needs_no_tag_to_count(self) -> None:
        """The basis disambiguates a zero; it is not a licence for the number."""
        assert not passes_liquidity(
            long_snapshot=(5_000_000.0, 300.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **_KW
        )


class TestHistoricalLiquidity:
    def test_roundtrip_and_snapshot_at(self, tmp_path) -> None:
        # row = oi 1M, bid_ask_pct 0.03, depth 80k -> snapshot (oi, depth, spread,
        # basis)
        path = _write_liquidity(
            tmp_path,
            [(T0, "BTCUSDT", "binance", 1_000_000.0, 0.03, 80_000.0)],
        )
        liq = HistoricalLiquidity.from_parquet(path)
        snap = liq.snapshot_at(symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"), at=T0 + timedelta(hours=1))
        # No depth_basis column in this fixture - an untagged window, as every
        # window before the collector grew the column.
        assert snap == (1_000_000.0, 80_000.0, 0.03, "")

    def test_no_lookahead(self, tmp_path) -> None:
        # rows: oi/spread/depth = 100/0.1/1.0 then 999/0.9/9.0 -> snapshots (oi,
        # depth, spread, basis) = (100,1,0.1,"") then (999,9,0.9,"")
        path = _write_liquidity(
            tmp_path,
            [
                (T0, "BTCUSDT", "binance", 100.0, 0.1, 1.0),
                (T0 + timedelta(hours=2), "BTCUSDT", "binance", 999.0, 0.9, 9.0),
            ],
        )
        liq = HistoricalLiquidity.from_parquet(path)
        sym, exch = Symbol("BTCUSDT"), Exchange("binance")
        # before any sample -> None
        assert liq.snapshot_at(symbol=sym, exchange=exch, at=T0 - timedelta(hours=1)) is None
        # between samples -> the earlier one, never the future one
        assert liq.snapshot_at(symbol=sym, exchange=exch, at=T0 + timedelta(hours=1)) == (100.0, 1.0, 0.1, "")
        # at/after the later sample -> the later one
        assert liq.snapshot_at(symbol=sym, exchange=exch, at=T0 + timedelta(hours=3)) == (999.0, 9.0, 0.9, "")

    def test_stale_snapshot_returns_none(self, tmp_path) -> None:
        path = _write_liquidity(tmp_path, [(T0, "BTCUSDT", "binance", 100.0, 0.1, 1.0)])
        liq = HistoricalLiquidity.from_parquet(path)
        # > 48h after the only sample -> treated as no data.
        assert (
            liq.snapshot_at(symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"), at=T0 + timedelta(hours=49))
            is None
        )

    def test_unknown_key_returns_none(self, tmp_path) -> None:
        path = _write_liquidity(tmp_path, [(T0, "BTCUSDT", "binance", 100.0, 0.1, 1.0)])
        liq = HistoricalLiquidity.from_parquet(path)
        assert liq.snapshot_at(symbol=Symbol("ETHUSDT"), exchange=Exchange("binance"), at=T0) is None
        assert liq.snapshot_at(symbol=Symbol("BTCUSDT"), exchange=Exchange("okx"), at=T0) is None

    def test_missing_dataset_yields_empty_reader(self, tmp_path) -> None:
        liq = HistoricalLiquidity.from_parquet(tmp_path / "does_not_exist")
        assert liq.is_empty()
        assert liq.snapshot_at(symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"), at=T0) is None

    def test_empty_dataset_dir_yields_empty_reader(self, tmp_path) -> None:
        empty = tmp_path / "liquidity"
        empty.mkdir()
        liq = HistoricalLiquidity.from_parquet(empty)
        assert liq.is_empty()
        assert liq.snapshot_at(symbol=Symbol("BTCUSDT"), exchange=Exchange("binance"), at=T0) is None

    def test_loaded_reader_is_not_empty(self, tmp_path) -> None:
        path = _write_liquidity(tmp_path, [(T0, "BTCUSDT", "binance", 100.0, 0.1, 1.0)])
        assert not HistoricalLiquidity.from_parquet(path).is_empty()


class TestPassesLiquidityDisabledSubChecks:
    """A zero threshold disables that sub-check - pins the `> 0` guard branches so a sweep can turn
    individual gates off.
    """

    def test_depth_check_disabled_when_ratio_zero(self) -> None:
        kw = {**_KW, "min_depth_ratio": 0.0}
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 300.0, 0.02), short_snapshot=_HEALTHY, position_usd=_POS, **kw
        )

    def test_short_depth_below_ratio_fails(self) -> None:
        # short leg depth fail - the long-leg depth test covers the long side.
        assert not passes_liquidity(
            long_snapshot=_HEALTHY, short_snapshot=(5_000_000.0, 300.0, 0.02), position_usd=_POS, **_KW
        )

    def test_all_spread_caps_disabled_when_zero(self) -> None:
        # A 2% spread on both legs would trip every cap; zeroing all three
        # spread thresholds disables them, so the pair passes.
        kw = {**_KW, "max_bid_ask_pct": 0.0, "long_spread_hard_cap": 0.0, "short_spread_hard_cap": 0.0}
        assert passes_liquidity(
            long_snapshot=(5_000_000.0, 50_000.0, 2.0),
            short_snapshot=(5_000_000.0, 50_000.0, 2.0),
            position_usd=_POS,
            **kw,
        )


class TestRefuseUnmeasuredShortLeg:
    def test_short_spread_unmeasured_is_refused_when_on(self) -> None:
        kw = {**_KW, "refuse_unmeasured": True}
        assert not passes_liquidity(
            long_snapshot=_HEALTHY, short_snapshot=(5_000_000.0, 50_000.0, 0.0), position_usd=_POS, **kw
        )
