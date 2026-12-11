"""Tests for backtester - domain types, state, and mini integration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backtester.domain.result import BacktestResult, CompletedTrade
from backtester.engine.state import SimulationState
from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


# BacktestResult


class TestBacktestResult:
    def test_finalize_computes_metrics(self):
        result = BacktestResult()
        result.trades = [
            CompletedTrade(
                symbol=Symbol("BTC"),
                long_exchange="aster",
                short_exchange="binance",
                opened_at=T0,
                closed_at=T0 + timedelta(hours=24),
                entry_score=Decimal("0.8"),
                entry_apr=Decimal("200"),
                hold_hours=Decimal(24),
                funding_pnl=Decimal("5"),
                basis_pnl=Decimal(0),
                total_fees=Decimal("1"),
                net_pnl=Decimal("4"),
                exit_reason=ExitReason.SPREAD_DECAYED,
            ),
            CompletedTrade(
                symbol=Symbol("ETH"),
                long_exchange="aster",
                short_exchange="binance",
                opened_at=T0,
                closed_at=T0 + timedelta(hours=12),
                entry_score=Decimal("0.6"),
                entry_apr=Decimal("150"),
                hold_hours=Decimal(12),
                funding_pnl=Decimal("-1"),
                basis_pnl=Decimal(0),
                total_fees=Decimal("0.5"),
                net_pnl=Decimal("-1.5"),
                exit_reason=ExitReason.RATE_STOP_LOSS,
            ),
        ]
        result.finalize(initial_capital=Decimal("2500"), days=Decimal("19"))

        assert result.total_trades == 2
        assert result.winning_trades == 1
        assert result.losing_trades == 1
        assert result.total_pnl == Decimal("2.5")
        assert result.win_rate == Decimal("0.5")

    def test_empty_result(self):
        result = BacktestResult()
        result.finalize(initial_capital=Decimal("2500"), days=Decimal("19"))
        assert result.total_trades == 0
        assert result.win_rate == Decimal(0)

    def test_profit_factor(self):
        result = BacktestResult()
        result.trades = [
            CompletedTrade(
                symbol=Symbol("A"),
                long_exchange="x",
                short_exchange="y",
                opened_at=T0,
                closed_at=T0 + timedelta(hours=1),
                entry_score=Decimal(1),
                entry_apr=Decimal(100),
                hold_hours=Decimal(1),
                funding_pnl=Decimal("10"),
                basis_pnl=Decimal(0),
                total_fees=Decimal(0),
                net_pnl=Decimal("10"),
                exit_reason=ExitReason.MANUAL,
            ),
            CompletedTrade(
                symbol=Symbol("B"),
                long_exchange="x",
                short_exchange="y",
                opened_at=T0,
                closed_at=T0 + timedelta(hours=1),
                entry_score=Decimal(1),
                entry_apr=Decimal(100),
                hold_hours=Decimal(1),
                funding_pnl=Decimal("-2"),
                basis_pnl=Decimal(0),
                total_fees=Decimal(0),
                net_pnl=Decimal("-2"),
                exit_reason=ExitReason.RATE_STOP_LOSS,
            ),
        ]
        result.finalize(Decimal("1000"), Decimal("1"))
        assert result.profit_factor == Decimal(5)  # 10 / 2


# SimulationState


class TestSimulationState:
    def test_open_and_close_position(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        pos = state.open_position(
            symbol=Symbol("BTCUSDT"),
            pair=_pair(),
            long_price=Price.of("60000"),
            short_price=Price.of("60010"),
            quantity=Quantity(Decimal("0.01")),
            entry_score=Decimal("0.8"),
            entry_apr=Decimal("200"),
            entry_fees=Decimal("0.5"),
            now=T0,
        )
        assert state.open_count == 1

        trade = state.close_position(
            pos,
            long_exit_price=Price.of("60100"),
            short_exit_price=Price.of("60110"),
            reason=ExitReason.SPREAD_DECAYED,
            exit_fees=Decimal("0.5"),
            ignore_basis_pnl=True,
            now=T0 + timedelta(hours=24),
        )
        assert state.open_count == 0
        assert trade.total_fees == Decimal("1.0")
        assert len(state.result.trades) == 1

    def test_funding_accrual_increases_pnl(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        pos = state.open_position(
            symbol=Symbol("BTCUSDT"),
            pair=_pair(),
            long_price=Price.of("100"),
            short_price=Price.of("100"),
            quantity=Quantity(Decimal("6")),
            entry_score=Decimal("0.7"),
            entry_apr=Decimal("180"),
            entry_fees=Decimal("0.3"),
            now=T0,
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("5"),
            occurred_at=T0 + timedelta(hours=8),
        )
        pos.pull_events()

        trade = state.close_position(
            pos,
            long_exit_price=Price.of("100"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.MANUAL,
            exit_fees=Decimal("0.3"),
            ignore_basis_pnl=True,
            now=T0 + timedelta(hours=24),
        )
        # net_pnl = funding(5) + basis(0) - fees(0.6) = 4.4
        assert trade.net_pnl == Decimal("4.4")

    def test_watermark_tracking(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        assert state.get_watermark("pos-1") is None
        state.set_watermark("pos-1", T0)
        assert state.get_watermark("pos-1") == T0
        state.set_watermark("pos-1", None)
        assert state.get_watermark("pos-1") is None


# Mini integration - synthetic data through full engine


class TestMiniBacktest:
    @pytest.mark.asyncio
    async def test_synthetic_backtest_produces_profitable_trades(self, tmp_path):
        """Create synthetic CSV with a large positive spread, run the engine, verify it opens positions
        and ends up profitable.
        """
        from backtester.di import load_backtest_data
        from backtester.domain.config import BacktestConfig, StaleFilterConfig
        from backtester.engine.simulator import run_backtest
        from bot.application.config_builders import (
            build_exit_config,
            build_filter_config,
            build_scoring_config,
        )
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
                    # Aster: rate_8h = 0.00008 -> hourly = 0.00001
                    FundingRateRecord(
                        timestamp=ts,
                        symbol="TESTUSDT",
                        exchange="aster",
                        rate=0.00001,
                        rate_8h=0.00008,
                        interval_hours=1,
                    ),
                    # Binance: rate_8h/rate ratio = 8 > 1.5 -> valid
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
        rates_path = tmp_path / FUNDING_RATES_DIRNAME
        prices_path = tmp_path / PRICES_HOURLY_DIRNAME

        cfg = {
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

        bt_config = BacktestConfig(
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
            ignore_basis_pnl=True,
            min_entry_score=Decimal("0.1"),
            # Synthetic prices are constant by design - disable the staleness
            # filter so the engine sees the rate-based opportunity.
            stale_filter=StaleFilterConfig(enabled=False),
        )

        rate_repo, prices = load_backtest_data(
            rates_path=rates_path,
            prices_path=prices_path,
        )
        result = await run_backtest(bt_config, rate_repo, prices)

        assert result.total_trades >= 1
        assert result.total_pnl > 0
        assert result.win_rate > 0

    @pytest.mark.asyncio
    async def test_exit_fill_lag_uses_later_price(self, tmp_path):
        """`exit_fill_lag_hours` must route the close fill through the price observable `lag` hours
        after the exit decision, not the same snapshot that triggered it.
        """
        from backtester.di import load_backtest_data
        from backtester.domain.config import BacktestConfig, StaleFilterConfig
        from backtester.engine.simulator import run_backtest
        from bot.application.config_builders import (
            build_exit_config,
            build_filter_config,
            build_scoring_config,
        )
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
            # Long leg (aster) ramps down gently; short leg (binance) flat.
            price_rows.extend(
                [
                    PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="aster", price=100.0 - 0.01 * h),
                    PriceRecord(timestamp=ts, symbol="TESTUSDT", exchange="binance", price=100.0),
                ]
            )
        writer.append_funding_rates(funding_rows)
        writer.append_prices(price_rows)
        rates_path = tmp_path / FUNDING_RATES_DIRNAME
        prices_path = tmp_path / PRICES_HOURLY_DIRNAME

        cfg = {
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
            "max_hold_days": 3,
            "bleeding_min_hold_hours": 14,
            "rolling_funding_hours": 0,
            "hard_stop_loss_pct": 0,
        }

        def _build(lag: Decimal) -> BacktestConfig:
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
                ignore_basis_pnl=False,
                min_entry_score=Decimal("0.1"),
                enable_liquidation=False,
                stale_filter=StaleFilterConfig(enabled=False),
                exit_fill_lag_hours=lag,
            )

        rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
        result_lag0 = await run_backtest(_build(Decimal(0)), rate_repo, prices)
        result_lag1 = await run_backtest(_build(Decimal(1)), rate_repo, prices)

        assert result_lag0.total_trades == result_lag1.total_trades >= 1
        # Falling long-leg price -> lagged fill sells lower -> strictly less
        # PnL.
        assert result_lag1.total_pnl < result_lag0.total_pnl

    @pytest.mark.asyncio
    async def test_liquidity_gate_drops_wide_spread_candidate(self, tmp_path):
        """With `liquidity_gating_enabled`, a symbol whose liquidity snapshot fails the spread cap on
        either leg never opens a trade, while a healthy symbol still does.
        """
        from backtester.di import load_backtest_data, load_backtest_liquidity
        from backtester.domain.config import BacktestConfig, StaleFilterConfig
        from backtester.engine.simulator import run_backtest
        from bot.application.config_builders import (
            build_exit_config,
            build_filter_config,
            build_scoring_config,
        )
        from data_daemon.domain.models import FundingRateRecord, LiquidityRecord, PriceRecord
        from data_daemon.infrastructure.persistence.parquet_writer import (
            ParquetMarketDataWriter,
        )
        from shared.market_data_schema import (
            FUNDING_RATES_DIRNAME,
            LIQUIDITY_DIRNAME,
            PRICES_HOURLY_DIRNAME,
        )

        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        funding_rows: list[FundingRateRecord] = []
        price_rows: list[PriceRecord] = []
        liq_rows: list[LiquidityRecord] = []
        for h in range(168):
            ts = T0 + timedelta(hours=h)
            for sym in ("TRADEUSDT", "GATEDUSDT"):
                funding_rows.extend(
                    [
                        FundingRateRecord(
                            timestamp=ts,
                            symbol=sym,
                            exchange="aster",
                            rate=0.00001,
                            rate_8h=0.00008,
                            interval_hours=1,
                        ),
                        FundingRateRecord(
                            timestamp=ts,
                            symbol=sym,
                            exchange="binance",
                            rate=0.00101,
                            rate_8h=0.00808,
                            interval_hours=8,
                        ),
                    ]
                )
                price_rows.extend(
                    [
                        PriceRecord(timestamp=ts, symbol=sym, exchange="aster", price=100.0),
                        PriceRecord(timestamp=ts, symbol=sym, exchange="binance", price=100.0),
                    ]
                )
                # GATEDUSDT's aster leg has a 2% spread - over the 1.5% hard
                # cap; every other leg is healthy. oi/depth left 0 (those
                # sub-checks skip), so only the spread gate fires.
                aster_spread = 2.0 if sym == "GATEDUSDT" else 0.01
                liq_rows.extend(
                    [
                        LiquidityRecord(
                            timestamp=ts,
                            symbol=sym,
                            exchange="aster",
                            oi_usd=0.0,
                            bid_ask_pct=aster_spread,
                            depth_usd=0.0,
                        ),
                        LiquidityRecord(
                            timestamp=ts, symbol=sym, exchange="binance", oi_usd=0.0, bid_ask_pct=0.01, depth_usd=0.0
                        ),
                    ]
                )
        writer.append_funding_rates(funding_rows)
        writer.append_prices(price_rows)
        writer.append_liquidity(liq_rows)
        rates_path = tmp_path / FUNDING_RATES_DIRNAME
        prices_path = tmp_path / PRICES_HOURLY_DIRNAME
        liquidity_path = tmp_path / LIQUIDITY_DIRNAME

        cfg = {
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

        def _build(*, gating: bool) -> BacktestConfig:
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
                ignore_basis_pnl=True,
                min_entry_score=Decimal("0.1"),
                stale_filter=StaleFilterConfig(enabled=False),
                liquidity_gating_enabled=gating,
            )

        rate_repo, prices = load_backtest_data(rates_path=rates_path, prices_path=prices_path)
        liquidity = load_backtest_liquidity(liquidity_path)

        gated = await run_backtest(_build(gating=True), rate_repo, prices, liquidity=liquidity)
        ungated = await run_backtest(_build(gating=False), rate_repo, prices, liquidity=liquidity)

        gated_syms = {str(t.symbol) for t in gated.trades}
        ungated_syms = {str(t.symbol) for t in ungated.trades}
        # Healthy symbol trades in both; wide-spread symbol only when ungated.
        assert "TRADEUSDT" in gated_syms
        assert "GATEDUSDT" not in gated_syms
        assert "GATEDUSDT" in ungated_syms


class TestMixedDepthBasisWarning:
    def test_a_mixed_dataset_warns(self, tmp_path) -> None:
        from datetime import UTC, datetime

        import polars as pl

        from backtester.data.historical_data import HistoricalLiquidity

        legacy_dir = tmp_path / "dt=2026-07-01"
        legacy_dir.mkdir(parents=True)
        pl.DataFrame(
            {
                "timestamp": [datetime(2026, 7, 1, tzinfo=UTC)],
                "symbol": ["BTCUSDT"],
                "exchange": ["okx"],
                "oi_usd": [1e6],
                "bid_ask_pct": [0.01],
                "depth_usd": [87e9],
                "best_bid": [60000.0],
                "best_ask": [60001.0],
            }
        ).write_parquet(legacy_dir / "cycle_a.parquet")
        tagged_dir = tmp_path / "dt=2026-08-03"
        tagged_dir.mkdir(parents=True)
        pl.DataFrame(
            {
                "timestamp": [datetime(2026, 8, 3, tzinfo=UTC)],
                "symbol": ["BTCUSDT"],
                "exchange": ["okx"],
                "oi_usd": [1e6],
                "bid_ask_pct": [0.01],
                "depth_usd": [9e6],
                "best_bid": [60000.0],
                "best_ask": [60001.0],
                "depth_basis": ["book"],
            }
        ).write_parquet(tagged_dir / "cycle_b.parquet")

        with pytest.warns(UserWarning, match="mixes depth bases"):
            HistoricalLiquidity.from_parquet(tmp_path)

    def test_a_clean_post_cutover_dataset_is_silent(self, tmp_path) -> None:
        import warnings
        from datetime import UTC, datetime

        import polars as pl

        from backtester.data.historical_data import HistoricalLiquidity

        tagged_dir = tmp_path / "dt=2026-08-03"
        tagged_dir.mkdir(parents=True)
        pl.DataFrame(
            {
                "timestamp": [datetime(2026, 8, 3, tzinfo=UTC)],
                "symbol": ["BTCUSDT"],
                "exchange": ["okx"],
                "oi_usd": [1e6],
                "bid_ask_pct": [0.01],
                "depth_usd": [9e6],
                "best_bid": [60000.0],
                "best_ask": [60001.0],
                "depth_basis": ["book"],
            }
        ).write_parquet(tagged_dir / "cycle_b.parquet")

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            HistoricalLiquidity.from_parquet(tmp_path)
