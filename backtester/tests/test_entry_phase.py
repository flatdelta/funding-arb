from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from backtester.di import load_backtest_data
from backtester.domain.config import BacktestConfig, StaleFilterConfig
from backtester.domain.trade_features import EntryPhase, hours_to_next_settlement
from backtester.engine.simulator import run_backtest
from bot.application.config_builders import build_exit_config, build_filter_config, build_scoring_config
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair
from data_daemon.domain.models import FundingRateRecord, PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
_HOURS = 96


# phase arithmetic


def test_hours_to_settlement_mid_window() -> None:
    assert hours_to_next_settlement(datetime(2026, 4, 1, 3, 0, tzinfo=UTC), 8) == Decimal(5)
    assert hours_to_next_settlement(datetime(2026, 4, 1, 3, 30, tzinfo=UTC), 8) == Decimal("4.5")


def test_hours_to_settlement_on_the_boundary_waits_a_full_interval() -> None:
    """(start, end]: a position opened at 08:00 has missed the 08:00 settlement - the accrual grid only
    pays strictly-later boundaries.
    """
    assert hours_to_next_settlement(datetime(2026, 4, 1, 8, 0, tzinfo=UTC), 8) == Decimal(8)
    assert hours_to_next_settlement(datetime(2026, 4, 1, 0, 0, tzinfo=UTC), 1) == Decimal(1)


def test_hours_to_settlement_wraps_at_midnight() -> None:
    """The grid is anchored at UTC midnight, like `st.hour % interval`."""
    assert hours_to_next_settlement(datetime(2026, 4, 1, 23, 45, tzinfo=UTC), 8) == Decimal("0.25")
    assert hours_to_next_settlement(datetime(2026, 4, 1, 22, 0, tzinfo=UTC), 4) == Decimal(2)


def test_nearest_leg_decides_the_phase() -> None:
    phase = EntryPhase(
        long_interval_h=8,
        short_interval_h=1,
        long_to_settle_h=Decimal(5),
        short_to_settle_h=Decimal("0.5"),
    )
    assert phase.nearest_to_settle_h == Decimal("0.5")


# engine wiring


def _write(tmp_path, *, aster_interval: int = 8):
    """Both legs on an 8h grid by default, so the phase is not pinned by an hourly-settling venue."""
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    frows: list[FundingRateRecord] = []
    prows: list[PriceRecord] = []
    for h in range(_HOURS):
        ts = T0 + timedelta(hours=h)
        for sym in ("AAAUSDT", "BBBUSDT"):
            frows.append(
                FundingRateRecord(
                    timestamp=ts,
                    symbol=sym,
                    exchange="aster",
                    rate=0.00001,
                    rate_8h=0.00008,
                    interval_hours=aster_interval,
                )
            )
            frows.append(
                FundingRateRecord(
                    timestamp=ts, symbol=sym, exchange="binance", rate=0.00101, rate_8h=0.00808, interval_hours=8
                )
            )
            prows.append(PriceRecord(timestamp=ts, symbol=sym, exchange="aster", price=100.0))
            prows.append(PriceRecord(timestamp=ts, symbol=sym, exchange="binance", price=100.0))
    writer.append_funding_rates(frows)
    writer.append_prices(prows)
    return tmp_path / FUNDING_RATES_DIRNAME, tmp_path / PRICES_HOURLY_DIRNAME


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


def _cfg(**overrides) -> BacktestConfig:
    base = {
        "scoring": build_scoring_config(_scoring()),
        "filters": build_filter_config(_scoring()),
        "exit": build_exit_config(_scoring()),
        "start": T0,
        "end": T0 + timedelta(hours=_HOURS),
        "position_size_usd": Decimal("600"),
        "tick_interval_minutes": 60,
        "exchange_pairs": (
            ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("binance"),
                dex_side=ExchangeKind.DEX,
            ),
        ),
        "fee_overrides": {"aster": Decimal("0"), "binance": Decimal("0.0002")},
        "min_entry_score": Decimal("0.1"),
        "stale_filter": StaleFilterConfig(enabled=False),
        "leverage": Decimal("4"),
    }
    base.update(overrides)
    return BacktestConfig(**base)


async def _run(tmp_path, cfg, *, aster_interval: int = 8):
    rates_path, prices_path = _write(tmp_path, aster_interval=aster_interval)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    return await run_backtest(cfg, rate_repo, prices)


async def test_phase_is_recorded_on_every_trade(tmp_path) -> None:
    """Unconstrained run: the feature is recorded and agrees with the arithmetic applied to the trade's
    own entry timestamp.
    """
    result = await _run(tmp_path, _cfg())
    assert result.trades
    for t in result.trades:
        assert t.entry_long_interval_h == 8
        assert t.entry_short_interval_h == 8
        assert t.entry_long_to_settle_h == hours_to_next_settlement(t.opened_at, 8)
        assert Decimal(0) < t.entry_long_to_settle_h <= Decimal(8)


async def test_gate_forces_entries_into_the_end_of_the_window(tmp_path) -> None:
    result = await _run(tmp_path, _cfg(entry_phase_max_hours=Decimal(2)))
    assert result.trades
    for t in result.trades:
        assert t.entry_long_to_settle_h <= Decimal(2)
        assert t.opened_at.hour % 8 in (6, 7)


async def test_gate_forces_entries_into_the_start_of_the_window(tmp_path) -> None:
    """Control arm: the same knob pushed the other way - enter right after a boundary, which is the
    phase that forfeits a settlement.
    """
    result = await _run(tmp_path, _cfg(entry_phase_min_hours=Decimal(7)))
    assert result.trades
    for t in result.trades:
        assert t.entry_long_to_settle_h >= Decimal(7)
        assert t.opened_at.hour % 8 in (0, 1)


async def test_coarse_leg_gate_ignores_the_hourly_leg(tmp_path) -> None:
    """With aster on 1h, the nearest settlement is never more than an hour away - gating on it would be
    nearly free and nearly worthless.
    """
    result = await _run(
        tmp_path,
        _cfg(entry_phase_leg="coarse", entry_phase_max_hours=Decimal(2)),
        aster_interval=1,
    )
    assert result.trades
    for t in result.trades:
        assert t.entry_long_interval_h == 1  # aster, the nearest leg
        assert t.entry_short_to_settle_h <= Decimal(2)  # binance, the gated one
        assert t.opened_at.hour % 8 in (6, 7)


async def test_nearest_leg_gate_binds_on_the_hourly_leg(tmp_path) -> None:
    """The same knob under the issue's own definition: it constrains only the position inside the hour,
    and leaves the 8h boundary free.
    """
    result = await _run(
        tmp_path,
        _cfg(entry_phase_leg="nearest", entry_phase_max_hours=Decimal(1)),
        aster_interval=1,
    )
    assert result.trades
    assert {t.opened_at.hour % 8 for t in result.trades} - {6, 7}
