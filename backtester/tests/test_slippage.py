"""Tests for the per-exchange slippage model in the backtester."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from backtester.config import _build_slippage_config
from backtester.domain.config import BacktestConfig, SlippageConfig, SlippageParams, StaleFilterConfig
from backtester.engine.simulator import (
    _apply_slippage,
    _lognormal_params,
    run_backtest,
    run_backtest_aggregated,
)
from bot.application.config_builders import (
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)
from bot.domain.value_objects.money import Price
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)


# Pure helper: _apply_slippage


class TestApplySlippage:
    """Sign convention and dispatch live in the pure helper."""

    def test_buy_raises_fill_price(self):
        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg)
        # 20 bps = 0.20% -> fill = 100 * 1.002 = 100.20
        assert fill.value == Decimal("100.200")
        assert bps == Decimal("20")

    def test_sell_lowers_fill_price(self):
        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "sell", Exchange("aster"), cfg)
        # 20 bps = 0.20% -> fill = 100 * 0.998 = 99.80
        assert fill.value == Decimal("99.800")
        assert bps == Decimal("20")

    def test_disabled_returns_price_unchanged(self):
        """enabled=False is the regression-guard escape hatch for old sweeps."""
        cfg = SlippageConfig(enabled=False, bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg)
        assert fill.value == Price.of("100").value
        assert bps == Decimal(0)

    def test_unconfigured_exchange_falls_back_to_penalty(self):
        """An exchange not present in bps_by_exchange falls back to a CONSERVATIVE PENALTY, not 0."""
        from backtester.domain.config import _UNCALIBRATED_SLIPPAGE_BPS

        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("some_unconfigured_venue"), cfg)
        assert bps == _UNCALIBRATED_SLIPPAGE_BPS
        assert bps > 0
        assert fill.value > Price.of("100").value  # buy -> penalized upward

    def test_per_exchange_bps_used(self):
        """Aster gets 20 bps, Binance gets 5 bps - the dispatch must pick the right one (caught a bug
        in an earlier draft that used the long_exchange's bps for both legs).
        """
        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20"), "binance": Decimal("5")})
        fill_aster, _ = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg)
        fill_binance, _ = _apply_slippage(Price.of("100"), "buy", Exchange("binance"), cfg)
        assert fill_aster.value == Decimal("100.200")
        assert fill_binance.value == Decimal("100.050")

    def test_override_bps_supersedes_table(self):
        """When the caller supplies override_bps (worst_case_spread), it is charged instead of the
        per-exchange table value.
        """
        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg, override_bps=Decimal("50"))
        assert bps == Decimal("50")
        assert fill.value == Decimal("100.500")  # 50 bps, not the table's 20

    def test_override_bps_zero_returns_unchanged(self):
        """A zero override (e.g. a zero-spread snapshot) takes no slippage."""
        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg, override_bps=Decimal("0"))
        assert bps == Decimal(0)
        assert fill.value == Price.of("100").value


# Config parsing: _build_slippage_config


class TestSlippageConfigParsing:
    def test_missing_block_yields_defaults(self):
        cfg = _build_slippage_config({})
        assert cfg.enabled is True
        assert cfg.model == "flat"
        # Defaults from the calibration table
        assert cfg.bps_by_exchange["aster"] == Decimal("20")
        assert cfg.bps_by_exchange["binance"] == Decimal("5")

    def test_block_overrides_fields(self):
        cfg = _build_slippage_config(
            {
                "slippage": {
                    "enabled": False,
                    "model": "flat",
                    "bps_by_exchange": {"aster": 30, "binance": 6},
                }
            }
        )
        assert cfg.enabled is False
        assert cfg.bps_by_exchange["aster"] == Decimal("30")
        assert cfg.bps_by_exchange["binance"] == Decimal("6")

    def test_unknown_model_rejected(self):
        with pytest.raises(ValueError, match=r"slippage\.model must be"):
            _build_slippage_config({"slippage": {"model": "bogus"}})

    def test_worst_case_spread_model_and_factor_parsed(self):
        """The adverse-fill stress model is accepted and its factor parsed."""
        cfg = _build_slippage_config({"slippage": {"model": "worst_case_spread", "worst_case_spread_factor": 2}})
        assert cfg.model == "worst_case_spread"
        assert cfg.worst_case_spread_factor == Decimal("2")

    def test_worst_case_spread_factor_defaults_to_one(self):
        cfg = _build_slippage_config({"slippage": {"model": "worst_case_spread"}})
        assert cfg.worst_case_spread_factor == Decimal("1")


# Integration: end-to-end through synthetic backtest


def _write_synthetic_parquet(tmp_path):
    """Mirror the rate / price layout from test_backtester.py's mini integration."""
    from data_daemon.domain.models import FundingRateRecord, PriceRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()

    funding_rows: list[FundingRateRecord] = []
    price_rows: list[PriceRecord] = []
    for h in range(168):
        ts = T0 + timedelta(hours=h)
        funding_rows.extend(
            [
                FundingRateRecord(
                    timestamp=ts,
                    symbol="TESTUSDT",
                    exchange="aster",
                    rate=0.00001,
                    rate_8h=0.00008,
                    interval_hours=1,
                ),
                FundingRateRecord(
                    timestamp=ts,
                    symbol="TESTUSDT",
                    exchange="binance",
                    rate=0.00101,
                    rate_8h=0.00808,
                    interval_hours=8,
                ),
            ]
        )
        price_rows.extend(
            [
                PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="aster", price=100.0),
                PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="binance", price=100.0),
            ]
        )
    writer.append_funding_rates(funding_rows)
    writer.append_prices(price_rows)
    return tmp_path / FUNDING_RATES_DIRNAME, tmp_path / PRICES_HOURLY_DIRNAME


def _strategy_cfg() -> dict:
    return {
        "w_persistence": 0.3,
        "w_breakeven": 0.3,
        "w_magnitude": 0.25,
        "w_entry_penalty": 0.1,
        "w_streak": 0.0,
        "breakeven_max_hours": 48,
        "min_rate_history_hours": 24,
        "min_avg_spread_3d_apr": 10,
        "min_rate_stability_3d": 0.5,
        "max_entry_spread_pct": -0.5,
        "min_hold_apr_24h": 5,
        "inversion_grace_hours": 4,
        "opp_cost_ratio": 2.0,
        "max_hold_days": 5,
        "bleeding_min_hold_hours": 14,
        "rolling_funding_hours": 0,
        "hard_stop_loss_pct": 0,
    }


def _make_bt_config(slippage: SlippageConfig, *, debug: bool = False) -> BacktestConfig:
    cfg = _strategy_cfg()
    return BacktestConfig(
        scoring=build_scoring_config(cfg),
        filters=build_filter_config(cfg),
        exit=build_exit_config(cfg),
        start=T0,
        end=T0 + timedelta(days=7),
        initial_capital_usd=Decimal("2500"),
        position_size_usd=Decimal("600"),
        max_positions=4,
        tick_interval_minutes=60,
        exchange_pairs=(
            ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
        ),
        fee_overrides={"aster": Decimal("0"), "binance": Decimal("0.0002")},
        ignore_basis_pnl=False,  # MUST be False for slippage to show in PnL
        min_entry_score=Decimal("0.1"),
        debug_symbols=frozenset(["TESTUSDT"]) if debug else frozenset(),
        slippage=slippage,
        # Synthetic prices are constant - staleness filter would reject everything.
        stale_filter=StaleFilterConfig(enabled=False),
    )


async def _run_with_slippage(
    tmp_path,
    slippage: SlippageConfig,
    *,
    debug: bool = False,
    rng: random.Random | None = None,
):
    from backtester.di import load_backtest_data

    rates_path, prices_path = _write_synthetic_parquet(tmp_path)
    bt_config = _make_bt_config(slippage, debug=debug)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    return await run_backtest(bt_config, rate_repo, prices, rng=rng)


async def _run_aggregated(
    tmp_path,
    slippage: SlippageConfig,
    *,
    runs: int,
    seed: int | None,
    workers: int | None = None,
):
    from backtester.di import load_backtest_data

    rates_path, prices_path = _write_synthetic_parquet(tmp_path)
    bt_config = _make_bt_config(slippage)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    return await run_backtest_aggregated(bt_config, rate_repo, prices, runs=runs, seed=seed, workers=workers)


class TestIntegrationSlippageEffect:
    """End-to-end: enable / disable slippage and compare PnL on a synthetic backtest where the only
    thing that varies is the slippage config.
    """

    @pytest.mark.asyncio
    async def test_disabled_matches_zero_bps(self, tmp_path):
        """Two paths should produce identical PnL: enabled=False, and enabled=True with a zero-bps
        table.
        """
        result_off = await _run_with_slippage(tmp_path, SlippageConfig(enabled=False))
        result_zero = await _run_with_slippage(
            tmp_path,
            SlippageConfig(
                enabled=True,
                bps_by_exchange={"aster": Decimal(0), "binance": Decimal(0)},
            ),
        )
        assert result_off.total_pnl == result_zero.total_pnl
        assert result_off.total_trades == result_zero.total_trades

    @pytest.mark.asyncio
    async def test_enabled_reduces_pnl_vs_disabled(self, tmp_path):
        """The cardinal property: enabling slippage must make backtests worse, not better."""
        result_off = await _run_with_slippage(tmp_path, SlippageConfig(enabled=False))
        result_on = await _run_with_slippage(
            tmp_path,
            SlippageConfig(bps_by_exchange={"aster": Decimal("20"), "binance": Decimal("5")}),
        )
        assert result_on.total_trades == result_off.total_trades
        assert result_on.total_pnl < result_off.total_pnl

    @pytest.mark.asyncio
    async def test_pnl_drag_matches_expected_magnitude(self, tmp_path):
        result_off = await _run_with_slippage(tmp_path, SlippageConfig(enabled=False))
        result_on = await _run_with_slippage(
            tmp_path,
            SlippageConfig(bps_by_exchange={"aster": Decimal("20"), "binance": Decimal("5")}),
        )
        per_trade_drag = (result_off.total_pnl - result_on.total_pnl) / result_on.total_trades
        assert Decimal("2.80") <= per_trade_drag <= Decimal("3.20"), (
            f"expected ~$3.00/trade drag, got {per_trade_drag}"
        )


# DEBUG_FILL logging


class TestDebugFillLogging:
    @pytest.mark.asyncio
    async def test_debug_fill_emitted_with_required_fields(self, tmp_path):
        with patch("backtester.engine.simulator.logger") as mock_logger:
            await _run_with_slippage(
                tmp_path,
                SlippageConfig(bps_by_exchange={"aster": Decimal("20"), "binance": Decimal("5")}),
                debug=True,
            )
        fill_calls = [c for c in mock_logger.info.call_args_list if c.args and c.args[0] == "DEBUG_FILL"]
        assert fill_calls, "expected at least one DEBUG_FILL event under debug"
        # Pick one open-side call and check it has every field downstream tools
        # rely on.
        open_calls = [c for c in fill_calls if c.kwargs.get("phase") == "open"]
        assert open_calls
        sample = open_calls[0].kwargs
        for key in (
            "phase",
            "symbol",
            "exchange",
            "side",
            "mid_price",
            "slippage_bps",
            "fill_price",
            "notional_usd",
            "cost_usd",
        ):
            assert key in sample, f"DEBUG_FILL missing field {key!r}"


# Lognormal moment matching


class TestLognormalParams:
    """The (mu, sigma) we hand to random.lognormvariate must produce a distribution whose *resulting*
    mean and stddev match what the user asked for.
    """

    def test_moment_match_recovers_target_mean(self):
        mu, sigma = _lognormal_params(mean=18.0, stddev=9.0)
        rng = random.Random(0)
        samples = [rng.lognormvariate(mu, sigma) for _ in range(20_000)]
        empirical_mean = sum(samples) / len(samples)
        # Tolerance +/-2% with N=20k samples.
        assert abs(empirical_mean - 18.0) < 18.0 * 0.02

    def test_moment_match_recovers_target_stddev(self):
        mu, sigma = _lognormal_params(mean=18.0, stddev=9.0)
        rng = random.Random(0)
        samples = [rng.lognormvariate(mu, sigma) for _ in range(20_000)]
        m = sum(samples) / len(samples)
        var = sum((s - m) ** 2 for s in samples) / len(samples)
        empirical_std = var**0.5
        # Looser tolerance on stddev since it's the second moment.
        assert abs(empirical_std - 9.0) < 9.0 * 0.05

    def test_zero_mean_returns_zero_params(self):
        # Edge case: degenerate distribution.
        mu, sigma = _lognormal_params(mean=0.0, stddev=0.0)
        assert mu == 0.0
        assert sigma == 0.0


# Sampled-model integration


_SAMPLED_PARAMS = {
    "aster": SlippageParams(mean_bps=Decimal("18"), stddev_bps=Decimal("9")),
    "binance": SlippageParams(mean_bps=Decimal("14"), stddev_bps=Decimal("12")),
}


class TestSampledModel:
    @pytest.mark.asyncio
    async def test_same_seed_is_deterministic(self, tmp_path):
        """A seeded run must be byte-for-byte reproducible."""
        cfg = SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS)
        a = await _run_with_slippage(tmp_path, cfg, rng=random.Random(42))
        b = await _run_with_slippage(tmp_path, cfg, rng=random.Random(42))
        assert a.total_pnl == b.total_pnl
        assert a.total_trades == b.total_trades

    @pytest.mark.asyncio
    async def test_different_seeds_produce_different_pnl(self, tmp_path):
        """Sanity-check that the rng is actually being consumed: two seeds produce different
        realizations.
        """
        cfg = SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS)
        a = await _run_with_slippage(tmp_path, cfg, rng=random.Random(1))
        b = await _run_with_slippage(tmp_path, cfg, rng=random.Random(2))
        assert a.total_pnl != b.total_pnl

    @pytest.mark.asyncio
    async def test_mean_converges_to_flat_with_same_mean_bps(self, tmp_path):
        """N runs of sampled with mean_bps=X should average to the flat run at X bps."""
        flat = await _run_with_slippage(
            tmp_path,
            SlippageConfig(
                model="flat",
                bps_by_exchange={"aster": Decimal("18"), "binance": Decimal("14")},
            ),
        )
        agg = await _run_aggregated(
            tmp_path,
            SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS),
            runs=30,
            seed=42,
        )
        diff = abs(agg.mean_total_pnl - flat.total_pnl)
        assert diff < Decimal("1.50"), (
            f"sampled mean ${agg.mean_total_pnl} vs flat ${flat.total_pnl} (diff ${diff} > tolerance $1.50)"
        )

    def test_sampled_helper_falls_back_when_rng_missing(self):
        """Defensive: if a direct caller of _apply_slippage requests sampled but doesn't pass an rng,
        it must not silently return 0 slippage.
        """
        cfg = SlippageConfig(
            model="sampled",
            bps_by_exchange={"aster": Decimal("18")},
            params_by_exchange=_SAMPLED_PARAMS,
        )
        fill, bps = _apply_slippage(Price.of("100"), "buy", Exchange("aster"), cfg, rng=None)
        # Falls back to flat 18 bps from bps_by_exchange.
        assert bps == Decimal("18")
        assert fill.value == Decimal("100.18")


# Aggregation


class TestAggregation:
    @pytest.mark.asyncio
    async def test_percentiles_are_ordered(self, tmp_path):
        """p25 <= median <= p75 <= p95 - basic sanity, but the easiest regression to introduce when
        shuffling the percentile helper.
        """
        agg = await _run_aggregated(
            tmp_path,
            SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS),
            runs=20,
            seed=7,
        )
        assert agg.p25_total_pnl <= agg.median_total_pnl
        assert agg.median_total_pnl <= agg.p75_total_pnl
        assert agg.p75_total_pnl <= agg.p95_total_pnl

    @pytest.mark.asyncio
    async def test_aggregation_is_seeded_reproducibly(self, tmp_path):
        cfg = SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS)
        a = await _run_aggregated(tmp_path, cfg, runs=5, seed=99)
        b = await _run_aggregated(tmp_path, cfg, runs=5, seed=99)
        assert a.mean_total_pnl == b.mean_total_pnl
        assert a.p95_total_pnl == b.p95_total_pnl
        c = await _run_aggregated(tmp_path, cfg, runs=5, seed=100)
        assert a.mean_total_pnl != c.mean_total_pnl

    @pytest.mark.asyncio
    async def test_parallel_matches_sequential(self, tmp_path):
        """workers>1 must produce a bit-identical aggregate to the sequential path for the same seed."""
        cfg = SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS)
        seq = await _run_aggregated(tmp_path, cfg, runs=4, seed=42)
        par = await _run_aggregated(tmp_path, cfg, runs=4, seed=42, workers=2)
        assert par.mean_total_pnl == seq.mean_total_pnl
        assert par.median_total_pnl == seq.median_total_pnl
        assert par.p25_total_pnl == seq.p25_total_pnl
        assert par.p75_total_pnl == seq.p75_total_pnl
        assert par.p95_total_pnl == seq.p95_total_pnl
        assert par.mean_total_trades == seq.mean_total_trades

    @pytest.mark.asyncio
    async def test_runs_must_be_positive(self, tmp_path):
        with pytest.raises(ValueError, match="runs must be >= 1"):
            await _run_aggregated(
                tmp_path,
                SlippageConfig(model="sampled", params_by_exchange=_SAMPLED_PARAMS),
                runs=0,
                seed=1,
            )


# Config parsing for sampled model


class TestSampledConfigParsing:
    def test_sampled_model_with_params_block(self):
        cfg = _build_slippage_config(
            {
                "slippage": {
                    "model": "sampled",
                    "params_by_exchange": {
                        "aster": {"mean_bps": 18, "stddev_bps": 9},
                        "binance": {"mean_bps": 14, "stddev_bps": 12},
                    },
                }
            }
        )
        assert cfg.model == "sampled"
        assert cfg.params_by_exchange["aster"].mean_bps == Decimal("18")
        assert cfg.params_by_exchange["aster"].stddev_bps == Decimal("9")
        assert cfg.params_by_exchange["binance"].mean_bps == Decimal("14")

    def test_sampled_falls_back_to_default_params_when_omitted(self):
        cfg = _build_slippage_config({"slippage": {"model": "sampled"}})
        assert cfg.model == "sampled"
        # Defaults from _DEFAULT_SLIPPAGE_PARAMS in domain/config.py
        assert cfg.params_by_exchange["aster"].mean_bps == Decimal("18")


class TestSlippageCoverageGuard:
    def test_flat_and_sampled_tables_cover_same_venues(self):
        from backtester.domain.config import _DEFAULT_SLIPPAGE_BPS, _DEFAULT_SLIPPAGE_PARAMS

        assert set(_DEFAULT_SLIPPAGE_BPS) == set(_DEFAULT_SLIPPAGE_PARAMS)

    def test_live_universe_is_calibrated(self):
        # Adding a new LIVE venue must update both the slippage tables and this
        # set - else its fills fall back to the conservative penalty unnoticed.
        from backtester.domain.config import _DEFAULT_SLIPPAGE_BPS

        live = {"aster", "hyperliquid", "binance", "okx", "bybit", "bitget"}
        missing = live - set(_DEFAULT_SLIPPAGE_BPS)
        assert not missing, f"live venues without calibrated bt slippage: {missing}"

    def test_uncalibrated_venue_gets_nonzero_penalty(self):
        from backtester.domain.config import _UNCALIBRATED_SLIPPAGE_BPS

        cfg = SlippageConfig(bps_by_exchange={"aster": Decimal("20")})
        _, bps = _apply_slippage(Price.of("100"), "buy", Exchange("brand_new_venue"), cfg)
        assert bps == _UNCALIBRATED_SLIPPAGE_BPS
        assert bps > 0


# worst_case_spread: adverse-fill stress from the measured top-of-book spread


def _write_synthetic_liquidity(tmp_path, *, aster_pct: float, binance_pct: float):
    """Write a constant-spread liquidity dataset for TESTUSDT (both legs)."""
    from data_daemon.domain.models import LiquidityRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import LIQUIDITY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    rows: list[LiquidityRecord] = []
    for h in range(168):
        ts = T0 + timedelta(hours=h)
        rows.append(
            LiquidityRecord(
                timestamp=ts,
                symbol="TESTUSDT",
                exchange="aster",
                oi_usd=1e9,
                bid_ask_pct=aster_pct,
                depth_usd=1e7,
            )
        )
        rows.append(
            LiquidityRecord(
                timestamp=ts,
                symbol="TESTUSDT",
                exchange="binance",
                oi_usd=1e9,
                bid_ask_pct=binance_pct,
                depth_usd=1e7,
            )
        )
    writer.append_liquidity(rows)
    return tmp_path / LIQUIDITY_DIRNAME


async def _run_with_liquidity(tmp_path, slippage, liquidity_path=None):
    from backtester.di import load_backtest_data, load_backtest_liquidity

    rates_path, prices_path = _write_synthetic_parquet(tmp_path)
    bt_config = _make_bt_config(slippage)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    liq = load_backtest_liquidity(liquidity_path) if liquidity_path is not None else None
    return await run_backtest(bt_config, rate_repo, prices, liquidity=liq)


def _make_engine(tmp_path, slippage, liquidity_path=None):
    """Build a bare `_BacktestEngine` for unit-testing the fill helpers."""
    from backtester.di import load_backtest_data, load_backtest_liquidity
    from backtester.engine.simulator import _BacktestEngine

    rates_path, prices_path = _write_synthetic_parquet(tmp_path)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    liq = load_backtest_liquidity(liquidity_path) if liquidity_path is not None else None
    return _BacktestEngine(_make_bt_config(slippage), rate_repo, prices, liquidity=liq)


class TestAdverseBpsHelper:
    """`_adverse_bps` turns a measured `bid_ask_pct` into the half-spread a taker crosses, in bps:
    pct/2 * 100 = pct * 50, scaled by the factor.
    """

    def test_half_spread_from_measured_pct(self, tmp_path):
        # aster spread 0.40% -> half-spread = 0.20% = 20 bps.
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.40, binance_pct=0.10)
        eng = _make_engine(tmp_path, SlippageConfig(model="worst_case_spread"), liquidity_path=liq)
        bps = eng._adverse_bps(Symbol("TESTUSDT"), Exchange("aster"), T0 + timedelta(hours=10))
        assert bps == Decimal("20.0")

    def test_factor_scales_the_half_spread(self, tmp_path):
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.40, binance_pct=0.10)
        eng = _make_engine(
            tmp_path,
            SlippageConfig(model="worst_case_spread", worst_case_spread_factor=Decimal("2")),
            liquidity_path=liq,
        )
        bps = eng._adverse_bps(Symbol("TESTUSDT"), Exchange("aster"), T0 + timedelta(hours=10))
        assert bps == Decimal("40.0")  # 20 bps * 2

    def test_no_snapshot_returns_none(self, tmp_path):
        """Empty liquidity -> None so the caller falls back to the flat table."""
        eng = _make_engine(tmp_path, SlippageConfig(model="worst_case_spread"))
        assert eng._adverse_bps(Symbol("TESTUSDT"), Exchange("aster"), T0) is None

    def test_zero_spread_returns_none(self, tmp_path):
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.0, binance_pct=0.0)
        eng = _make_engine(tmp_path, SlippageConfig(model="worst_case_spread"), liquidity_path=liq)
        assert eng._adverse_bps(Symbol("TESTUSDT"), Exchange("aster"), T0 + timedelta(hours=10)) is None


class TestFillHelper:
    """`_fill` consults the measured spread only under the worst_case model; every other model (and a
    missing snapshot) uses the flat bps table.
    """

    def test_worst_case_uses_measured_spread(self, tmp_path):
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.40, binance_pct=0.10)
        eng = _make_engine(
            tmp_path,
            SlippageConfig(model="worst_case_spread", bps_by_exchange={"aster": Decimal("5")}),
            liquidity_path=liq,
        )
        # measured 20 bps wins over the table's 5 bps.
        _, bps = eng._fill(Price.of("100"), "buy", Exchange("aster"), Symbol("TESTUSDT"), T0 + timedelta(hours=10))
        assert bps == Decimal("20.0")

    def test_worst_case_falls_back_to_table_without_snapshot(self, tmp_path):
        eng = _make_engine(
            tmp_path,
            SlippageConfig(model="worst_case_spread", bps_by_exchange={"aster": Decimal("7")}),
        )
        _, bps = eng._fill(Price.of("100"), "buy", Exchange("aster"), Symbol("TESTUSDT"), T0)
        assert bps == Decimal("7")

    def test_flat_model_ignores_liquidity(self, tmp_path):
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.40, binance_pct=0.10)
        eng = _make_engine(
            tmp_path,
            SlippageConfig(model="flat", bps_by_exchange={"aster": Decimal("5")}),
            liquidity_path=liq,
        )
        _, bps = eng._fill(Price.of("100"), "buy", Exchange("aster"), Symbol("TESTUSDT"), T0 + timedelta(hours=10))
        assert bps == Decimal("5")  # table, not the 20 bps measured spread


class TestWorstCaseSpreadIntegration:
    """End-to-end: the stress is wired into every fill point and its drag equals the flat model when
    the spreads map to the same bps.
    """

    @pytest.mark.asyncio
    async def test_matches_flat_when_spreads_map_to_same_bps(self, tmp_path):
        """aster 0.40%->20bps, binance 0.10%->5bps must reproduce flat(20/5)."""
        liq = _write_synthetic_liquidity(tmp_path, aster_pct=0.40, binance_pct=0.10)
        result_worst = await _run_with_liquidity(
            tmp_path, SlippageConfig(model="worst_case_spread"), liquidity_path=liq
        )
        result_flat = await _run_with_liquidity(
            tmp_path,
            SlippageConfig(bps_by_exchange={"aster": Decimal("20"), "binance": Decimal("5")}),
        )
        assert result_worst.total_trades == result_flat.total_trades
        assert result_worst.total_pnl == result_flat.total_pnl

    @pytest.mark.asyncio
    async def test_wider_measured_spread_drags_pnl_more(self, tmp_path):
        narrow = _write_synthetic_liquidity(tmp_path / "narrow", aster_pct=0.10, binance_pct=0.10)
        wide = _write_synthetic_liquidity(tmp_path / "wide", aster_pct=1.0, binance_pct=0.10)
        result_narrow = await _run_with_liquidity(
            tmp_path / "narrow", SlippageConfig(model="worst_case_spread"), liquidity_path=narrow
        )
        result_wide = await _run_with_liquidity(
            tmp_path / "wide", SlippageConfig(model="worst_case_spread"), liquidity_path=wide
        )
        assert result_wide.total_trades == result_narrow.total_trades
        assert result_wide.total_pnl < result_narrow.total_pnl

    @pytest.mark.asyncio
    async def test_factor_amplifies_drag(self, tmp_path):
        liq1 = _write_synthetic_liquidity(tmp_path / "f1", aster_pct=0.40, binance_pct=0.10)
        liq2 = _write_synthetic_liquidity(tmp_path / "f2", aster_pct=0.40, binance_pct=0.10)
        result_f1 = await _run_with_liquidity(
            tmp_path / "f1", SlippageConfig(model="worst_case_spread"), liquidity_path=liq1
        )
        result_f2 = await _run_with_liquidity(
            tmp_path / "f2",
            SlippageConfig(model="worst_case_spread", worst_case_spread_factor=Decimal("2")),
            liquidity_path=liq2,
        )
        assert result_f2.total_pnl < result_f1.total_pnl


# book_impact: the model that knows how big the order is


def test_book_impact_charges_half_spread_plus_size() -> None:
    """bps = (half_spread + 100 * notional / depth_usd) * factor."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from backtester.data.historical_data import HistoricalLiquidity
    from backtester.domain.config import SlippageConfig
    from backtester.engine.simulator import _BacktestEngine

    at = datetime(2026, 8, 5, tzinfo=UTC)

    class _Book(HistoricalLiquidity):
        def __init__(self, depth: float, spread_pct: float) -> None:
            super().__init__()
            self._depth, self._spread = depth, spread_pct

        def snapshot_at(self, *, symbol, exchange, at):
            return (1_000_000.0, self._depth, self._spread)

    engine = _BacktestEngine.__new__(_BacktestEngine)
    engine._config = type("C", (), {"slippage": SlippageConfig(model="book_impact")})()
    engine._liquidity = _Book(depth=28_000.0, spread_pct=0.10)

    small = engine._book_impact_bps(Symbol("AAAUSDT"), Exchange("binance"), at, Decimal(300))
    large = engine._book_impact_bps(Symbol("AAAUSDT"), Exchange("binance"), at, Decimal(1800))
    # half-spread 0.10% -> 5 bps; impact 100*300/28000 = 1.07 bps; x1.17
    assert small == pytest.approx(Decimal("7.10"), abs=Decimal("0.05"))
    assert large == pytest.approx(Decimal("13.36"), abs=Decimal("0.05"))
    assert large > small

    engine._liquidity = _Book(depth=0.0, spread_pct=0.10)
    assert engine._book_impact_bps(Symbol("AAAUSDT"), Exchange("binance"), at, Decimal(300)) is None

    class _NoBook(HistoricalLiquidity):
        def snapshot_at(self, *, symbol, exchange, at):
            return None

    # No snapshot -> None, so the caller charges the conservative flat table
    # rather than a free fill.
    engine._liquidity = _NoBook()
    assert engine._book_impact_bps(Symbol("AAAUSDT"), Exchange("binance"), at, Decimal(300)) is None


def test_book_impact_is_wired_into_the_fill_path() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from backtester.data.historical_data import HistoricalLiquidity
    from backtester.domain.config import SlippageConfig
    from backtester.engine.simulator import _BacktestEngine
    from bot.domain.value_objects.money import Price

    at = datetime(2026, 8, 5, tzinfo=UTC)

    class _Book(HistoricalLiquidity):
        def snapshot_at(self, *, symbol, exchange, at):
            return (1_000_000.0, 20_000.0, 0.10)

    engine = _BacktestEngine.__new__(_BacktestEngine)
    engine._config = type("C", (), {"slippage": SlippageConfig(model="book_impact")})()
    engine._liquidity = _Book()
    engine._rng = None

    small_px, small_bps = engine._fill(
        Price(Decimal(100)), "buy", Exchange("binance"), Symbol("AAAUSDT"), at, notional=Decimal(200)
    )
    large_px, large_bps = engine._fill(
        Price(Decimal(100)), "buy", Exchange("binance"), Symbol("AAAUSDT"), at, notional=Decimal(2000)
    )
    assert large_bps > small_bps
    assert large_px.value > small_px.value > Decimal(100)


def test_book_impact_factor_is_configurable() -> None:
    cfg = _build_slippage_config({"slippage": {"model": "book_impact", "book_impact_factor": 2}})
    assert cfg.model == "book_impact"
    assert cfg.book_impact_factor == Decimal(2)


def _scoring_engine(cost_model: str, book: tuple[float, float, float] | None):
    """An engine stub carrying only what `_scoring_crossing_bps` reads."""
    from backtester.data.historical_data import HistoricalLiquidity
    from backtester.engine.simulator import _BacktestEngine
    from bot.domain.services.config import FilterConfig
    from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct

    class _Book(HistoricalLiquidity):
        def snapshot_at(self, *, symbol, exchange, at):
            return book

    filters = FilterConfig(
        min_rate_history_hours=Decimal(24),
        min_avg_spread_3d_apr=AnnualRate.from_percent("100"),
        min_rate_stability_3d=Ratio.from_fraction("0.5"),
        max_entry_spread_pct=SlippagePct.from_percent("-1"),
        scoring_cost_model=cost_model,
    )
    engine = _BacktestEngine.__new__(_BacktestEngine)
    engine._config = type(
        "C",
        (),
        {
            "slippage": SlippageConfig(model="book_impact"),
            "filters": filters,
            "position_size_usd": Decimal(300),
            "pessimistic_basis_bps_factor": Decimal("0.75"),
        },
    )()
    engine._liquidity = _Book()
    engine._scoring_half_spread_bps = {"binance": Decimal(5)}
    return engine


def test_scoring_crossing_static_reads_the_table_times_the_factor() -> None:
    from bot.domain.value_objects.symbol import Exchange, Symbol

    at = datetime(2026, 8, 5, tzinfo=UTC)
    engine = _scoring_engine("static", book=(1_000_000.0, 28_000.0, 0.10))
    assert engine._scoring_crossing_bps(Symbol("AAAUSDT"), Exchange("binance"), at) == Decimal("3.75")
    assert engine._scoring_crossing_bps(Symbol("AAAUSDT"), Exchange("gate"), at) == Decimal(0)


def test_scoring_crossing_book_prices_a_full_size_order() -> None:
    from bot.domain.value_objects.symbol import Exchange, Symbol

    at = datetime(2026, 8, 5, tzinfo=UTC)
    engine = _scoring_engine("book_impact", book=(1_000_000.0, 28_000.0, 0.10))
    bps = engine._scoring_crossing_bps(Symbol("AAAUSDT"), Exchange("binance"), at)
    assert bps == pytest.approx(Decimal("7.10"), abs=Decimal("0.01"))


def test_scoring_crossing_book_falls_back_to_static_when_unmeasured() -> None:
    from bot.domain.value_objects.symbol import Exchange, Symbol

    at = datetime(2026, 8, 5, tzinfo=UTC)
    engine = _scoring_engine("book_impact", book=None)
    assert engine._scoring_crossing_bps(Symbol("AAAUSDT"), Exchange("binance"), at) == Decimal("3.75")


@pytest.mark.parametrize(("table", "gate_bps"), [("profile", Decimal(5)), ("slippage", None)])
def test_engine_reads_the_configured_half_spread_table(table: str, gate_bps: Decimal | None) -> None:
    """ "profile" is the live scorer's table (gate has a row); the legacy fill table has none, which is
    why it scored gate legs at 0 bps.
    """
    from backtester.config import build_backtest_config
    from backtester.engine.simulator import _BacktestEngine

    config = build_backtest_config({"pessimistic_basis_table": table}, days=1)
    engine = _BacktestEngine(config, rate_repo=None, prices=None)  # type: ignore[arg-type]
    assert engine._scoring_half_spread_bps.get("gate") == gate_bps


def test_pessimistic_basis_table_is_validated() -> None:
    from backtester.config import _pessimistic_basis_table

    assert _pessimistic_basis_table({}) == "profile"
    assert _pessimistic_basis_table({"pessimistic_basis_table": "profile"}) == "profile"
    with pytest.raises(ValueError, match="pessimistic_basis_table"):
        _pessimistic_basis_table({"pessimistic_basis_table": "book"})
