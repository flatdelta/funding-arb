"""Phantom-liquidation guard regression tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backtester.di import load_backtest_data
from backtester.domain.config import BacktestConfig, StaleFilterConfig
from backtester.engine.simulator import run_backtest
from bot.application.config_builders import (
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)
from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)


def _scoring_cfg() -> dict:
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


def _write_synthetic_parquet(tmp_path, *, spike_at_hour: int, short_spike_to: float, long_move_to: float):
    """Aster long / Binance short."""
    from data_daemon.domain.models import FundingRateRecord, PriceRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()

    funding_rows: list[FundingRateRecord] = []
    price_rows: list[PriceRecord] = []
    for h in range(72):
        ts = T0 + timedelta(hours=h)
        funding_rows.extend(
            [
                FundingRateRecord(
                    timestamp=ts, symbol="TESTUSDT", exchange="aster", rate=0.00001, rate_8h=0.00008, interval_hours=1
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
        if h < spike_at_hour:
            aster_p, binance_p = 100.0, 100.0
        else:
            aster_p, binance_p = float(long_move_to), float(short_spike_to)
        price_rows.extend(
            [
                PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="aster", price=aster_p),
                PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="binance", price=binance_p),
            ]
        )
    writer.append_funding_rates(funding_rows)
    writer.append_prices(price_rows)
    return tmp_path / FUNDING_RATES_DIRNAME, tmp_path / PRICES_HOURLY_DIRNAME


def _make_bt_config(*, phantom_guard: bool, hedge_break_pct: str):
    return BacktestConfig(
        scoring=build_scoring_config(_scoring_cfg()),
        filters=build_filter_config(_scoring_cfg()),
        exit=build_exit_config(_scoring_cfg()),
        start=T0,
        end=T0 + timedelta(hours=72),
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
        ignore_basis_pnl=False,
        min_entry_score=Decimal("0.1"),
        stale_filter=StaleFilterConfig(enabled=False),
        leverage=Decimal("4"),
        phantom_liquidation_zero_surviving_leg=phantom_guard,
        liquidation_hedge_break_pct=Decimal(hedge_break_pct),
    )


@pytest.mark.asyncio
async def test_guard_on_liquidation_records_a_loss(tmp_path):
    """With guard on: spike that liquidates short leg results in a NET LOSS."""
    rates_path, prices_path = _write_synthetic_parquet(
        tmp_path,
        spike_at_hour=30,
        short_spike_to=140.0,  # +40% on short -> short liquidates at 4x
        long_move_to=130.0,
    )
    cfg = _make_bt_config(phantom_guard=True, hedge_break_pct="0.02")
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    result = await run_backtest(cfg, rate_repo, prices)

    liq_trades = [t for t in result.trades if t.exit_reason == ExitReason.LIQUIDATED]
    assert liq_trades, "scenario should have triggered at least one liquidation"
    for t in liq_trades:
        assert t.net_pnl < 0, f"guard ON must give negative net_pnl on liq, got {t.net_pnl}"


@pytest.mark.asyncio
async def test_guard_off_restores_legacy_phantom_profit(tmp_path):
    """With guard OFF: same scenario produces (potentially) positive basis_pnl on the surviving leg -
    the bug we're guarding against.
    """
    rates_path, prices_path = _write_synthetic_parquet(
        tmp_path,
        spike_at_hour=30,
        short_spike_to=140.0,
        long_move_to=130.0,
    )
    cfg = _make_bt_config(phantom_guard=False, hedge_break_pct="0")
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    result = await run_backtest(cfg, rate_repo, prices)

    liq_trades = [t for t in result.trades if t.exit_reason == ExitReason.LIQUIDATED]
    assert liq_trades, "scenario should have triggered at least one liquidation"
    assert any(t.basis_pnl > Decimal("20") for t in liq_trades), (
        "guard OFF must let surviving leg realise mark-to-market gain (the unguarded behaviour)"
    )


@pytest.mark.asyncio
async def test_guard_pnl_strictly_worse_than_legacy(tmp_path):
    """Direct A/B: same scenario, guard on vs OFF - guard MUST produce worse (more negative) net_pnl."""
    rates_path, prices_path = _write_synthetic_parquet(
        tmp_path,
        spike_at_hour=30,
        short_spike_to=140.0,
        long_move_to=130.0,
    )
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)

    cfg_on = _make_bt_config(phantom_guard=True, hedge_break_pct="0.02")
    cfg_off = _make_bt_config(phantom_guard=False, hedge_break_pct="0")

    result_on = await run_backtest(cfg_on, rate_repo, prices)
    result_off = await run_backtest(cfg_off, rate_repo, prices)

    on_liqs = [t for t in result_on.trades if t.exit_reason == ExitReason.LIQUIDATED]
    off_liqs = [t for t in result_off.trades if t.exit_reason == ExitReason.LIQUIDATED]
    assert on_liqs and off_liqs

    on_total = sum((t.net_pnl for t in on_liqs), Decimal(0))
    off_total = sum((t.net_pnl for t in off_liqs), Decimal(0))
    assert on_total < off_total, f"guard must reduce liquidation PnL: on={on_total}, off={off_total}"
