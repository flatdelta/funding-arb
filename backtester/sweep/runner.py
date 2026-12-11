"""Sweep runner -- spawn-pool parallel backtesting."""

from __future__ import annotations

import asyncio
import multiprocessing as mp
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import structlog

from backtester.domain.config import BacktestConfig
from backtester.domain.result import BacktestResult
from backtester.engine.simulator import run_backtest


logger = structlog.get_logger("backtester.sweep")

# Shared data (populated by _init_worker on Pool startup)
_shared_rate_repo = None
_shared_prices = None
_shared_liquidity = None


def _init_worker(rate_repo, prices, liquidity) -> None:  # type: ignore[no-untyped-def]
    """Initialize worker with shared data references."""
    global _shared_rate_repo, _shared_prices, _shared_liquidity
    _shared_rate_repo = rate_repo
    _shared_prices = prices
    _shared_liquidity = liquidity


@dataclass
class SweepResult:
    config_index: int
    config: BacktestConfig
    result: BacktestResult


def _run_one_shared(args: tuple) -> tuple[int, BacktestResult | str]:
    idx, config = args
    try:
        assert _shared_rate_repo is not None
        assert _shared_prices is not None
        result = asyncio.run(run_backtest(config, _shared_rate_repo, _shared_prices, liquidity=_shared_liquidity))
        return (idx, result)
    except Exception as e:
        return (idx, str(e))


def run_sweep(
    configs: list[BacktestConfig],
    *,
    rates_path: str | Path,
    prices_path: str | Path,
    liquidity_path: str | Path | None = None,
    liquidity_depth_basis: Iterable[str] | None = None,
    workers: int | None = None,
) -> list[SweepResult]:
    if workers is None:
        workers = min(mp.cpu_count() or 4, len(configs), 8)

    logger.info("sweep_start", configs=len(configs), workers=workers, mode="spawn")

    results: list[SweepResult] = []

    from backtester.di import load_backtest_data, load_backtest_liquidity

    spans = [(c.start, c.end) for c in configs]
    window = (min(s for s, _ in spans), max(e for _, e in spans)) if spans else None
    # The union over the sweep, not per config: the readers are shared by every
    # worker, so they must cover any venue or symbol any config can reach.
    # Scoping to that union still skips whatever the whole sweep never touches,
    # which is what the loaders would otherwise materialise as Python objects .
    exchanges = sorted(
        {p.long_exchange.name for c in configs for p in c.exchange_pairs}
        | {p.short_exchange.name for c in configs for p in c.exchange_pairs}
    )
    symbols: set[str] | None = set()
    for c in configs:
        if not c.symbol_filter:
            symbols = None
            break
        assert symbols is not None
        symbols |= {str(sym) for sym in c.symbol_filter}
    rate_repo, prices = load_backtest_data(
        rates_path=str(rates_path),
        prices_path=str(prices_path),
        window=window,
        symbols=symbols,
        exchanges=exchanges or None,
    )
    # Liquidity is only consulted when a config sets `liquidity_gating_enabled`;
    # an empty reader (no path) makes the gate a no-op.
    liquidity = (
        load_backtest_liquidity(
            str(liquidity_path),
            depth_basis=liquidity_depth_basis,
            window=window,
            symbols=symbols,
            exchanges=exchanges or None,
        )
        if liquidity_path is not None
        else None
    )
    logger.info("data_loaded", mode="shared")

    fork_args = [(i, cfg) for i, cfg in enumerate(configs)]

    with mp.get_context("spawn").Pool(
        workers, initializer=_init_worker, initargs=(rate_repo, prices, liquidity)
    ) as pool:
        for idx, raw_result in pool.imap_unordered(_run_one_shared, fork_args):
            if isinstance(raw_result, str):
                logger.warning("sweep_worker_failed", index=idx, error=raw_result)
                continue
            results.append(
                SweepResult(
                    config_index=idx,
                    config=configs[idx],
                    result=raw_result,
                )
            )

    results.sort(key=lambda r: r.result.total_pnl, reverse=True)
    logger.info(
        "sweep_complete",
        total=len(results),
        best_pnl=float(results[0].result.total_pnl) if results else 0,
    )
    return results
