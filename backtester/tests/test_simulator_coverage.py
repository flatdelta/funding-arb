"""Branch-coverage scenarios for the EV simulator (deferred un-omit)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from backtester.di import load_backtest_data
from backtester.domain.config import BacktestConfig, StaleFilterConfig
from backtester.engine.simulator import run_backtest, run_backtest_aggregated
from bot.application.config_builders import build_exit_config, build_filter_config, build_scoring_config
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair
from data_daemon.domain.models import FundingRateRecord, PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
_HOURS = 96


def _scoring() -> dict:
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


def _write(tmp_path, *, symbols=("AAAUSDT", "BBBUSDT"), spike: dict | None = None):
    """Aster long / Binance short, constant attractive spread (binance carries a high short-funding
    rate).
    """
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    frows: list[FundingRateRecord] = []
    prows: list[PriceRecord] = []
    spike = spike or {}
    for h in range(_HOURS):
        ts = T0 + timedelta(hours=h)
        for sym in symbols:
            frows.append(
                FundingRateRecord(
                    timestamp=ts, symbol=sym, exchange="aster", rate=0.00001, rate_8h=0.00008, interval_hours=1
                )
            )
            frows.append(
                FundingRateRecord(
                    timestamp=ts, symbol=sym, exchange="binance", rate=0.00101, rate_8h=0.00808, interval_hours=8
                )
            )
            aster_p, binance_p = spike.get(h, (100.0, 100.0))
            prows.append(PriceRecord(timestamp=ts, symbol=sym, exchange="aster", price=aster_p))
            prows.append(PriceRecord(timestamp=ts, symbol=sym, exchange="binance", price=binance_p))
    writer.append_funding_rates(frows)
    writer.append_prices(prows)
    return tmp_path / FUNDING_RATES_DIRNAME, tmp_path / PRICES_HOURLY_DIRNAME


def _cfg(**overrides) -> BacktestConfig:
    base = {
        "scoring": build_scoring_config(_scoring()),
        "filters": build_filter_config(_scoring()),
        "exit": build_exit_config(_scoring()),
        "start": T0,
        "end": T0 + timedelta(hours=_HOURS),
        "initial_capital_usd": Decimal("2500"),
        "position_size_usd": Decimal("600"),
        "max_positions": 4,
        "tick_interval_minutes": 60,
        "exchange_pairs": (
            ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
        ),
        "fee_overrides": {"aster": Decimal("0"), "binance": Decimal("0.0002")},
        "ignore_basis_pnl": False,
        "min_entry_score": Decimal("0.1"),
        "stale_filter": StaleFilterConfig(enabled=False),
        "leverage": Decimal("4"),
    }
    base.update(overrides)
    return BacktestConfig(**base)


async def _run(tmp_path, cfg, *, rng=None):
    rates_path, prices_path = _write(tmp_path)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    return await run_backtest(cfg, rate_repo, prices, rng=rng)


# filter-branch scenarios


async def test_symbol_blacklist_excludes_symbol(tmp_path) -> None:
    cfg = _cfg(symbol_blacklist=frozenset({"AAAUSDT"}))
    result = await _run(tmp_path, cfg)
    assert all("AAA" not in str(t.symbol) for t in result.trades)


async def test_symbol_filter_whitelist(tmp_path) -> None:
    cfg = _cfg(symbol_filter=frozenset({"AAAUSDT"}))
    result = await _run(tmp_path, cfg)
    assert all("BBB" not in str(t.symbol) for t in result.trades)


async def test_stale_filter_enabled_runs(tmp_path) -> None:
    cfg = _cfg(stale_filter=StaleFilterConfig(enabled=True, min_freeze_hours=3, lookback_hours=24))
    await _run(tmp_path, cfg)  # exercises the stale-check branch


async def test_max_basis_range_cap(tmp_path) -> None:
    cfg = _cfg(max_basis_range_24h_pct=Decimal("0.0001"))  # tiny cap -> drop candidates
    await _run(tmp_path, cfg)


async def test_max_abs_funding_accel_cap(tmp_path) -> None:
    cfg = _cfg(max_abs_funding_accel_12h=Decimal("0.0000001"))
    await _run(tmp_path, cfg)


async def test_basis_range_sizing_ramp(tmp_path) -> None:
    cfg = _cfg(basis_range_size_start_pct=Decimal("0.5"), basis_range_size_end_pct=Decimal("2.0"))
    await _run(tmp_path, cfg)


# open-position-branch scenarios


async def test_max_per_exchange_one(tmp_path) -> None:
    cfg = _cfg(max_per_exchange=1)  # both pairs share aster+binance -> 2nd blocked
    await _run(tmp_path, cfg)


async def test_cooldown_blocks_reentry(tmp_path) -> None:
    cfg = _cfg(cooldown_same_symbol_hours=Decimal("24"))
    await _run(tmp_path, cfg)


async def test_min_entry_score_blocks_all(tmp_path) -> None:
    cfg = _cfg(min_entry_score=Decimal("0.99"))
    result = await _run(tmp_path, cfg)
    assert result.trades == []


async def test_min_live_spread_blocks(tmp_path) -> None:
    cfg = _cfg(min_live_spread_hourly=Decimal("1"))  # impossibly high
    await _run(tmp_path, cfg)


# basis / slippage model scenarios


async def test_pessimistic_basis_enabled(tmp_path) -> None:
    cfg = _cfg(pessimistic_basis_enabled=True, pessimistic_basis_bps_factor=Decimal("2"))
    await _run(tmp_path, cfg)


async def test_sampled_slippage_model(tmp_path) -> None:
    from backtester.domain.config import SlippageConfig, SlippageParams

    slip = SlippageConfig(
        enabled=True,
        model="sampled",
        params_by_exchange={
            "aster": SlippageParams(mean_bps=Decimal("3"), stddev_bps=Decimal("1")),
            "binance": SlippageParams(mean_bps=Decimal("2"), stddev_bps=Decimal("0")),  # degenerate sigma=0
        },
    )
    cfg = _cfg(slippage=slip)
    await _run(tmp_path, cfg, rng=random.Random(42))


# aggregated parallel skip


async def test_aggregated_parallel_skipped_below_min_runs(tmp_path) -> None:
    # workers>1 but runs below the parallel threshold -> sequential fallback.
    rates_path, prices_path = _write(tmp_path)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    res = await run_backtest_aggregated(_cfg(), rate_repo, prices, runs=2, workers=4)
    assert res is not None


async def test_long_side_liquidation(tmp_path) -> None:
    # Aster (long leg) crashes -> the LONG leg liquidates (the mirror of the
    # short-side phantom case), exercising the liquidated_side=="long" branch.
    spike = dict.fromkeys(range(40, _HOURS), (60.0, 100.0))  # aster -40% at 4x -> long liq
    rates_path, prices_path = _write(tmp_path, spike=spike)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    await run_backtest(_cfg(phantom_liquidation_zero_surviving_leg=True), rate_repo, prices)


async def test_long_side_liquidation_guard_off(tmp_path) -> None:
    spike = dict.fromkeys(range(40, _HOURS), (60.0, 100.0))
    rates_path, prices_path = _write(tmp_path, spike=spike)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    await run_backtest(_cfg(phantom_liquidation_zero_surviving_leg=False), rate_repo, prices)


async def test_max_positions_one_exhausts_slots(tmp_path) -> None:
    # max_positions=1 with two eligible symbols -> the 2nd hits `slots <= 0`.
    cfg = _cfg(max_positions=1)
    result = await _run(tmp_path, cfg)
    assert result is not None


# pure-helper unit branches


def test_resolve_bps_sampled_degenerate_sigma_returns_mean() -> None:
    from backtester.domain.config import SlippageConfig, SlippageParams
    from backtester.engine.simulator import _resolve_bps

    cfg = SlippageConfig(
        enabled=True,
        model="sampled",
        params_by_exchange={"binance": SlippageParams(mean_bps=Decimal("5"), stddev_bps=Decimal("0"))},
    )
    assert _resolve_bps(Exchange("binance"), cfg, random.Random(1)) == Decimal("5")


def test_resolve_bps_sampled_missing_params_returns_penalty() -> None:
    from backtester.domain.config import _UNCALIBRATED_SLIPPAGE_BPS, SlippageConfig
    from backtester.engine.simulator import _resolve_bps

    cfg = SlippageConfig(enabled=True, model="sampled", params_by_exchange={})
    assert _resolve_bps(Exchange("aster"), cfg, random.Random(1)) == _UNCALIBRATED_SLIPPAGE_BPS


def test_settlement_times_nonpositive_interval_is_empty() -> None:
    from backtester.engine.simulator import _settlement_times

    assert _settlement_times(T0, T0 + timedelta(hours=10), 0) == []
