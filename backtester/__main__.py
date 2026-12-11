"""CLI entry point: `python -m backtester <command>`."""

import asyncio
import csv
from datetime import UTC, datetime
from pathlib import Path

import click
import structlog

from backtester.domain.result import BacktestResult
from shared.logging import setup_logging


def _parse_date(s: str) -> datetime:
    try:
        return datetime.fromisoformat(s).replace(tzinfo=UTC)
    except ValueError:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)


def _export_trades_csv(result: BacktestResult, path: str) -> None:
    """Export per-trade data to CSV for post-hoc analysis."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "symbol",
                "long_exchange",
                "short_exchange",
                "opened_at",
                "closed_at",
                "hold_hours",
                "entry_score",
                "entry_apr",
                "funding_pnl",
                "basis_pnl",
                "total_fees",
                "net_pnl",
                "exit_reason",
                "exit_branch",
                "entry_long_interval_h",
                "entry_short_interval_h",
                "entry_long_to_settle_h",
                "entry_short_to_settle_h",
            ]
        )
        for t in result.trades:
            w.writerow(
                [
                    str(t.symbol),
                    t.long_exchange,
                    t.short_exchange,
                    t.opened_at.isoformat(),
                    t.closed_at.isoformat(),
                    f"{t.hold_hours:.4f}",
                    f"{t.entry_score:.6f}",
                    f"{t.entry_apr:.4f}",
                    f"{t.funding_pnl:.6f}",
                    f"{t.basis_pnl:.6f}",
                    f"{t.total_fees:.6f}",
                    f"{t.net_pnl:.6f}",
                    t.exit_reason.value,
                    t.exit_branch or "",
                    t.entry_long_interval_h,
                    t.entry_short_interval_h,
                    f"{t.entry_long_to_settle_h:.4f}",
                    f"{t.entry_short_to_settle_h:.4f}",
                ]
            )
    structlog.get_logger().info("trades_csv_written", path=str(out), count=len(result.trades))


@click.group()
def cli():
    """Backtester for cross-venue funding rate arbitrage (DEX-CEX by default; CEX-CEX behind
    allow_cex_cex).
    """


@cli.command()
@click.argument("config_path", default="config.json")
@click.option("--days", "-d", default=19, help="Lookback period in days.")
@click.option("--start", "-s", default=None, help="Start date: YYYY-MM-DD.")
@click.option("--end", "-e", default=None, help="End date: YYYY-MM-DD.")
@click.option("--symbols", default=None, help="Comma-separated symbol whitelist.")
@click.option(
    "--exclude-symbols",
    "exclude_syms",
    default=None,
    help="Comma-separated symbol blacklist (excludes from universe - e.g. pump-and-dump outliers).",
)
@click.option("--debug", "debug_syms", default=None, help="Comma-separated symbols for verbose logging.")
@click.option(
    "--trades-csv",
    "trades_csv",
    default=None,
    help="Path to write per-trade CSV for post-hoc analysis (e.g. concentration, APR distribution).",
)
@click.option(
    "--runs",
    default=1,
    type=int,
    help="Stochastic runs to aggregate. >1 only useful with slippage.model='sampled'; "
    "the flat model is deterministic so extra runs return identical results.",
)
@click.option("--seed", default=None, type=int, help="Master RNG seed (sub-seeds derived deterministically).")
@click.option(
    "--workers",
    default=None,
    type=int,
    help="Parallel workers for stochastic runs. Fork-only (Linux); on macOS the request is "
    "ignored and the sequential path runs. Engaged when runs >= 4.",
)
def run(
    config_path: str,
    days: int,
    start: str | None,
    end: str | None,
    symbols: str | None,
    exclude_syms: str | None,
    debug_syms: str | None,
    trades_csv: str | None,
    runs: int,
    seed: int | None,
    workers: int | None,
) -> None:
    setup_logging(level="INFO", log_dir="logs")
    asyncio.run(
        _run(config_path, days, start, end, symbols, exclude_syms, debug_syms, trades_csv, runs, seed, workers)
    )


async def _run(
    config_path: str,
    days: int,
    start_str: str | None,
    end_str: str | None,
    symbols_str: str | None,
    exclude_str: str | None,
    debug_str: str | None,
    trades_csv: str | None,
    runs: int,
    seed: int | None,
    workers: int | None,
) -> None:
    from backtester.config import build_backtest_config
    from backtester.config.loader import load_config
    from backtester.di import load_backtest_data, load_backtest_liquidity
    from backtester.engine.simulator import run_backtest, run_backtest_aggregated
    from backtester.reporting.console import print_aggregated_summary, print_summary

    raw = load_config(config_path)

    start_dt = _parse_date(start_str) if start_str else None
    end_dt = _parse_date(end_str) if end_str else None
    symbol_filter = frozenset(s.strip().upper() for s in symbols_str.split(",")) if symbols_str else frozenset()
    symbol_blacklist = frozenset(s.strip().upper() for s in exclude_str.split(",")) if exclude_str else None
    debug_symbols = frozenset(s.strip().upper() for s in debug_str.split(",")) if debug_str else frozenset()

    bt_config = build_backtest_config(
        raw,
        days=days,
        start=start_dt,
        end=end_dt,
        symbol_filter=symbol_filter,
        symbol_blacklist=symbol_blacklist,
        debug_symbols=debug_symbols,
    )

    period = f"{bt_config.start:%Y-%m-%d} to {bt_config.end:%Y-%m-%d}"
    structlog.get_logger().info(
        "backtest_start",
        period=period,
        pairs=len(bt_config.exchange_pairs),
        symbol_filter=list(symbol_filter) or "all",
        debug_symbols=list(debug_symbols) or "none",
        runs=runs,
        seed=seed,
    )

    # The venues this run can actually put a leg on. Every row the readers keep
    # for any other venue becomes Python objects the run never reads , so the
    # universe is passed down rather than filtered after.
    run_exchanges = sorted(
        {p.long_exchange.name for p in bt_config.exchange_pairs}
        | {p.short_exchange.name for p in bt_config.exchange_pairs}
    )
    rate_repo, prices = load_backtest_data(
        rates_path=raw.get("funding_rates_path", "data_ccxt/market/funding_rates"),
        prices_path=raw.get("prices_path", "data_ccxt/market/prices_hourly"),
        window=(bt_config.start, bt_config.end),
        symbols=symbol_filter or None,
        exchanges=run_exchanges,
    )
    liquidity = load_backtest_liquidity(
        raw.get("liquidity_path", "data_ccxt/market/liquidity"),
        depth_basis=raw.get("liquidity_depth_basis"),
        window=(bt_config.start, bt_config.end),
        symbols=symbol_filter or None,
        exchanges=run_exchanges,
    )

    if runs > 1:
        agg = await run_backtest_aggregated(
            bt_config, rate_repo, prices, runs=runs, seed=seed, workers=workers, liquidity=liquidity
        )
        print_aggregated_summary(agg, title=f"Backtest {period} (N={runs})")
        if trades_csv:
            # Export the median run for per-trade analysis -- a single
            # representative draw is more useful than a flattened mean.
            pnls = [r.total_pnl for r in agg.individual]
            median_idx = sorted(range(len(pnls)), key=lambda i: pnls[i])[len(pnls) // 2]
            _export_trades_csv(agg.individual[median_idx], trades_csv)
        return

    import random as _random

    # PRNG for simulation reproducibility, not cryptography.
    rng = _random.Random(seed) if seed is not None else None  # noqa: S311
    result = await run_backtest(bt_config, rate_repo, prices, rng=rng, liquidity=liquidity)
    print_summary(result, title=f"Backtest {period}")

    if trades_csv:
        _export_trades_csv(result, trades_csv)


@cli.command()
@click.argument("config_path", default="config.json")
@click.option("--days", "-d", default=30, help="Lookback period in days.")
@click.option("--start", "-s", default=None, help="Start date: YYYY-MM-DD.")
@click.option("--end", "-e", default=None, help="End date: YYYY-MM-DD.")
@click.option("--configs", "-n", default=500, help="Number of random configs.")
@click.option("--workers", "-w", default=None, type=int, help="Parallel workers.")
@click.option("--seed", default=None, type=int, help="Random seed.")
@click.option("--top", default=20, help="Show top N results.")
@click.option("--save", default=5, help="Save top N configs as JSON files.")
@click.option(
    "--trades-dir",
    default=None,
    help="Write each config's per-trade CSV here (cfg000.csv, cfg001.csv, ...). "
    "The sweep already holds every trade in memory; without this they are "
    "summarised and thrown away, which is why post-hoc decompositions have had "
    "to re-run the sweep to get them back.",
)
def sweep(
    config_path: str,
    days: int,
    start: str | None,
    end: str | None,
    configs: int,
    workers: int | None,
    seed: int | None,
    top: int,
    save: int,
    trades_dir: str | None,
) -> None:
    """Run parameter sweep: test N random configs in parallel."""
    setup_logging(level="INFO", log_dir="logs")

    from backtester.config.loader import load_config
    from backtester.sweep.config_generator import generate_configs
    from backtester.sweep.reporting import print_sweep_summary
    from backtester.sweep.runner import run_sweep

    raw = load_config(config_path)
    logger = structlog.get_logger()

    start_dt = _parse_date(start) if start else None
    end_dt = _parse_date(end) if end else None

    logger.info("generating_configs", n=configs, days=days, seed=seed)
    sweep_configs = generate_configs(
        base_raw=raw,
        n=configs,
        days=days,
        start=start_dt,
        end=end_dt,
        seed=seed,
    )

    rates_path = raw.get("funding_rates_path", "data_ccxt/market/funding_rates")
    prices_path = raw.get("prices_path", "data_ccxt/market/prices_hourly")
    liquidity_path = raw.get("liquidity_path", "data_ccxt/market/liquidity")

    results = run_sweep(
        sweep_configs,
        rates_path=rates_path,
        prices_path=prices_path,
        liquidity_path=liquidity_path,
        liquidity_depth_basis=raw.get("liquidity_depth_basis"),
        workers=workers,
    )
    print_sweep_summary(results, top_n=top, base_raw=raw, save_configs=save)

    if trades_dir:
        out = Path(trades_dir)
        out.mkdir(parents=True, exist_ok=True)
        for r in results:
            _export_trades_csv(r.result, str(out / f"cfg{r.config_index:03d}.csv"))
        logger.info("sweep_trades_written", directory=str(out), configs=len(results))


if __name__ == "__main__":
    cli()
