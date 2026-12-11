from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backtester.config import build_backtest_config
from backtester.di import load_backtest_data
from backtester.domain.config import BacktestConfig, StaleFilterConfig
from backtester.domain.ranking_model import RankingModel, build_ranking_model, feature_values
from backtester.engine.simulator import run_backtest
from bot.application.config_builders import build_exit_config, build_filter_config, build_scoring_config
from bot.domain.entities.pair_stats import PairStats
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Price
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from data_daemon.domain.models import FundingRateRecord, PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME


T0 = datetime(2026, 4, 1, tzinfo=UTC)
_HOURS = 96


# the model object


def test_predict_is_the_standardised_dot_product() -> None:
    model = RankingModel(
        features=("a", "b"),
        mean=(1.0, 10.0),
        std=(2.0, 5.0),
        weights=(3.0, -1.0),
        intercept=0.5,
    )
    # (5-1)/2 * 3 + (20-10)/5 * -1 + 0.5 = 6 - 2 + 0.5
    assert model.predict({"a": 5.0, "b": 20.0}) == pytest.approx(4.5)


def test_malformed_model_is_refused() -> None:
    with pytest.raises(ValueError, match="malformed"):
        RankingModel(features=("a", "b"), mean=(1.0,), std=(1.0,), weights=(1.0,))
    with pytest.raises(ValueError, match="zero standard deviation"):
        RankingModel(features=("a",), mean=(1.0,), std=(0.0,), weights=(1.0,))


def test_absent_block_means_rank_by_score() -> None:
    assert build_ranking_model(None) is None
    assert build_ranking_model({}) is None


def _stats(*, long_hourly: str, short_hourly: str, iv: int = 8) -> PairStats:
    pair = ExchangePair(long_exchange=Exchange("aster"), short_exchange=Exchange("binance"), dex_side=ExchangeKind.DEX)
    spread = Spread(
        long_rate=FundingRate(Decimal(long_hourly) * iv, iv),
        short_rate=FundingRate(Decimal(short_hourly) * iv, iv),
    )
    return PairStats(
        symbol=Symbol("AAAUSDT"),
        pair=pair,
        current_spread=spread,
        long_price=Price(Decimal(100)),
        short_price=Price(Decimal(101)),
        avg_spread_apr_3d=AnnualRate(Decimal("2.0")),
        avg_spread_apr_7d=AnnualRate(Decimal("1.8")),
        stability_3d=Ratio(Decimal("0.9")),
        stability_7d=Ratio(Decimal("0.9")),
        streak_hours=Decimal(12),
        max_negative_streak_h=Decimal(0),
        spread_decay_4h=Ratio(Decimal("0.1")),
        total_samples=72,
        data_hours=Decimal(72),
        entry_basis=SlippagePct(Decimal("0.001")),
        liquidity_score=Ratio.one(),
    )


def test_round_trip_cost_matches_the_studys_definition() -> None:
    """Taker in and out on both legs, plus slippage in and out on both - the same quantity the weight
    was fitted against.
    """
    values = feature_values(
        _stats(long_hourly="0.00001", short_hourly="0.00002"),
        long_taker=Decimal("0.00045"),
        short_taker=Decimal("0.0004"),
        long_slippage_bps=Decimal(20),
        short_slippage_bps=Decimal(5),
    )
    assert values["round_trip_cost"] == pytest.approx(2 * (0.00045 + 0.0004) + 2 * (25 / 10_000))
    assert values["current_apr"] == pytest.approx(0.00001 * 8760)
    assert values["long_interval_h"] == 8


# the engine path


def _write(tmp_path):
    """Two symbols with DIFFERENT spreads, so an ordering exists to change: BBB carries the higher
    current rate, AAA the steadier one.
    """
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    frows, prows = [], []
    for h in range(_HOURS):
        ts = T0 + timedelta(hours=h)
        for sym, short_rate in (("AAAUSDT", 0.00101), ("BBBUSDT", 0.00151)):
            frows.append(
                FundingRateRecord(
                    timestamp=ts, symbol=sym, exchange="aster", rate=0.00001, rate_8h=0.00008, interval_hours=8
                )
            )
            frows.append(
                FundingRateRecord(
                    timestamp=ts,
                    symbol=sym,
                    exchange="binance",
                    rate=short_rate,
                    rate_8h=short_rate * 8,
                    interval_hours=8,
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
        "max_positions": 1,  # one slot -> the ordering decides which symbol trades
        "exchange_pairs": (
            ExchangePair(
                long_exchange=Exchange("aster"), short_exchange=Exchange("binance"), dex_side=ExchangeKind.DEX
            ),
        ),
        "fee_overrides": {"aster": Decimal("0"), "binance": Decimal("0.0002")},
        "min_entry_score": Decimal("0.1"),
        "stale_filter": StaleFilterConfig(enabled=False),
        "leverage": Decimal("4"),
    }
    base.update(overrides)
    return BacktestConfig(**base)


async def _run(tmp_path, cfg):
    rates_path, prices_path = _write(tmp_path)
    rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
    return await run_backtest(cfg, rate_repo, prices)


def _one_feature_model(feature: str, weight: float) -> RankingModel:
    return RankingModel(features=(feature,), mean=(0.0,), std=(1.0,), weights=(weight,))


async def test_model_ranks_and_can_invert_the_choice(tmp_path) -> None:
    """With a single slot, ranking on +current_apr picks the high-rate symbol and ranking on
    -current_apr picks the other one.
    """
    high = await _run(tmp_path, _cfg(ranking_model=_one_feature_model("current_apr", 1.0)))
    low = await _run(tmp_path, _cfg(ranking_model=_one_feature_model("current_apr", -1.0)))
    assert {str(t.symbol) for t in high.trades} == {"BBBUSDT"}
    assert {str(t.symbol) for t in low.trades} == {"AAAUSDT"}


async def test_no_model_is_unchanged(tmp_path) -> None:
    """The default path must be bit-for-bit what it was: every historical sweep and the four canonical
    windows depend on it.
    """
    baseline = await _run(tmp_path, _cfg())
    again = await _run(tmp_path, _cfg(ranking_model=None))
    assert [(str(t.symbol), t.net_pnl) for t in baseline.trades] == [(str(t.symbol), t.net_pnl) for t in again.trades]


def test_config_loader_accepts_a_model_path(tmp_path) -> None:
    import json

    path = tmp_path / "model.json"
    path.write_text(
        json.dumps({"features": ["current_apr"], "mean": [0.0], "std": [1.0], "weights": [2.0], "intercept": 0.1})
    )
    cfg = build_backtest_config({"ranking_model": str(path)}, days=1)
    assert cfg.ranking_model is not None
    assert cfg.ranking_model.predict({"current_apr": 1.0}) == pytest.approx(2.1)
    assert build_backtest_config({}, days=1).ranking_model is None
