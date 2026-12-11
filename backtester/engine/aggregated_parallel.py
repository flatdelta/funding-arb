"""Spawn-pool parallel runner for stochastic aggregated backtests."""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import random

import structlog

from backtester.data.historical_data import HistoricalLiquidity, HistoricalPrices
from backtester.domain.config import BacktestConfig
from backtester.domain.result import BacktestResult
from backtester.engine.simulator import run_backtest
from bot.application.ports.rate_repository import RateRepository


logger = structlog.get_logger("backtester.engine.aggregated_parallel")

# Workers read these via the fork-inherited globals; never mutated.
_shared_rate_repo: RateRepository | None = None
_shared_prices: HistoricalPrices | None = None
_shared_derived_intervals: dict[str, int] | None = None
_shared_liquidity: HistoricalLiquidity | None = None


def _init_worker(rate_repo, prices, derived_intervals, liquidity) -> None:  # type: ignore[no-untyped-def]
    global _shared_rate_repo, _shared_prices, _shared_derived_intervals, _shared_liquidity
    _shared_rate_repo = rate_repo
    _shared_prices = prices
    _shared_derived_intervals = derived_intervals
    _shared_liquidity = liquidity


def _run_one_seeded(args: tuple[int, BacktestConfig, int]) -> tuple[int, BacktestResult | str]:
    idx, config, sub_seed = args
    try:
        assert _shared_rate_repo is not None
        assert _shared_prices is not None
        rng = random.Random(sub_seed)  # noqa: S311 - simulation reproducibility, not crypto
        result = asyncio.run(
            run_backtest(
                config,
                _shared_rate_repo,
                _shared_prices,
                derived_intervals=_shared_derived_intervals,
                rng=rng,
                liquidity=_shared_liquidity,
            )
        )
        return (idx, result)
    except Exception as e:
        return (idx, f"{type(e).__name__}: {e}")


def run_aggregated_parallel(
    config: BacktestConfig,
    rate_repo: RateRepository,
    prices: HistoricalPrices,
    derived_intervals: dict[str, int] | None,
    sub_seeds: list[int],
    workers: int,
    liquidity: HistoricalLiquidity | None = None,
) -> list[BacktestResult]:
    """Run len(sub_seeds) backtests across a fork pool. Returns results in sub_seeds order so the
    caller's aggregation is identical to the sequential path.
    """
    args = [(i, config, seed) for i, seed in enumerate(sub_seeds)]
    by_index: dict[int, BacktestResult] = {}
    failures: list[tuple[int, str]] = []

    ctx = mp.get_context("spawn")
    with ctx.Pool(
        workers,
        initializer=_init_worker,
        initargs=(rate_repo, prices, derived_intervals, liquidity),
    ) as pool:
        for idx, raw in pool.imap_unordered(_run_one_seeded, args):
            if isinstance(raw, str):
                failures.append((idx, raw))
                continue
            by_index[idx] = raw

    if failures:
        # Fail loud - a partial aggregation would silently bias the
        # distribution toward whatever runs happened to succeed.
        raise RuntimeError(f"{len(failures)}/{len(sub_seeds)} parallel runs failed; first error: {failures[0][1]}")

    return [by_index[i] for i in range(len(sub_seeds))]
