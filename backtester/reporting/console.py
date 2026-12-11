"""Console reporting for backtest results."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

import click

from backtester.domain.result import (
    AggregatedBacktestResult,
    BacktestResult,
    CompletedTrade,
)


def print_summary(result: BacktestResult, *, title: str = "Backtest") -> None:
    """Print a comprehensive formatted summary to stdout."""
    _print_header(result, title)
    if result.trades:
        _print_pnl_structure(result)
        _print_exchange_breakdown(result)
        _print_symbol_breakdown(result)
        _print_exit_analysis(result)
        _print_trade_table(result)
    click.echo()


def print_aggregated_summary(agg: AggregatedBacktestResult, *, title: str = "Backtest (aggregated)") -> None:
    """Print stochastic-run summary: distribution stats over N runs."""
    w = 70
    click.echo(f"\n{'=' * w}")
    click.echo(f"  {title}")
    click.echo(f"{'=' * w}")
    click.echo(f"  Runs:              {agg.runs}")
    click.echo(f"  Mean trades / run: {agg.mean_total_trades:.1f}")
    click.echo(f"  Mean win rate:     {agg.mean_win_rate * 100:.1f}%")
    click.echo()
    click.echo("  Total PnL distribution:")
    click.echo(f"    mean   = ${agg.mean_total_pnl:>9.2f}    stddev = ${agg.stddev_total_pnl:>9.2f}")
    click.echo(f"    p25    = ${agg.p25_total_pnl:>9.2f}    p75    = ${agg.p75_total_pnl:>9.2f}")
    click.echo(f"    median = ${agg.median_total_pnl:>9.2f}    p95    = ${agg.p95_total_pnl:>9.2f}")
    click.echo()
    click.echo("  Per-run total PnL (sorted):")
    sorted_runs = sorted(agg.individual, key=lambda r: r.total_pnl)
    for i, r in enumerate(sorted_runs):
        click.echo(f"    [{i + 1:>3}] ${r.total_pnl:>9.2f}  ({r.total_trades} trades)")
    click.echo()


# Header


def _print_header(result: BacktestResult, title: str) -> None:
    w = 70
    click.echo(f"\n{'=' * w}")
    click.echo(f"  {title}")
    click.echo(f"{'=' * w}")
    click.echo(f"  Trades:        {result.total_trades:<8}Win Rate:     {result.win_rate * 100:.1f}%")
    click.echo(
        f"  Win / Loss:    {result.winning_trades} / {result.losing_trades:<5}Profit Factor:{result.profit_factor:.2f}"
    )

    if result.trades:
        avg_hold = sum((t.hold_hours for t in result.trades), Decimal(0)) / len(result.trades)
        best = max(result.trades, key=lambda t: t.net_pnl)
        worst = min(result.trades, key=lambda t: t.net_pnl)
        click.echo(f"  Avg Hold:      {avg_hold:.0f}h       Best: ${best.net_pnl:.2f} ({best.symbol.value})")
        click.echo(f"  {'':25}Worst: ${worst.net_pnl:.2f} ({worst.symbol.value})")

    click.echo(f"  {'-' * (w - 2)}")
    click.echo(f"  Total PnL:     ${result.total_pnl:>8.2f}")

    basis = result.total_pnl - result.total_funding + result.total_fees
    click.echo(
        f"  Funding:       ${result.total_funding:>8.2f}   ({_pct(result.total_funding, result.total_pnl)}% of PnL)"
    )
    click.echo(f"  Basis:         ${basis:>8.2f}   ({_pct(basis, result.total_pnl)}% of PnL)")
    click.echo(f"  Fees:          ${result.total_fees:>8.2f}")
    click.echo(f"  {'-' * (w - 2)}")
    click.echo(f"  Duration:      {result.duration_days:.0f} days")
    click.echo(f"  Monthly:       {result.monthly_return_pct:.1f}%")
    click.echo(f"  Annualized:    {result.annualized_return_pct:.1f}%")
    click.echo(f"{'=' * w}")


# PnL Structure


def _print_pnl_structure(result: BacktestResult) -> None:
    liq = [t for t in result.trades if t.exit_reason.value == "liquidated"]
    normal = [t for t in result.trades if t.exit_reason.value != "liquidated"]

    click.echo("\n  PnL Structure")
    click.echo(f"  {'-' * 60}")
    click.echo(f"  {'':20} {'Trades':>6} {'PnL':>10} {'Funding':>10} {'Basis':>10}")
    click.echo(f"  {'-' * 60}")
    _print_pnl_row("Normal exits", normal)
    _print_pnl_row("Liquidations", liq)


def _print_pnl_row(label: str, trades: list[CompletedTrade]) -> None:
    pnl = sum((t.net_pnl for t in trades), Decimal(0))
    funding = sum((t.funding_pnl for t in trades), Decimal(0))
    basis = sum((t.basis_pnl for t in trades), Decimal(0))
    click.echo(f"  {label:<20} {len(trades):>6} ${pnl:>9.2f} ${funding:>9.2f} ${basis:>9.2f}")


# Exchange Pairs


def _print_exchange_breakdown(result: BacktestResult) -> None:
    pair_stats: dict[str, dict] = defaultdict(
        lambda: {
            "trades": 0,
            "pnl": Decimal(0),
            "funding": Decimal(0),
            "wins": 0,
            "liqs": 0,
        }
    )

    for t in result.trades:
        key = f"{t.short_exchange}/{t.long_exchange}"
        s = pair_stats[key]
        s["trades"] += 1
        s["pnl"] += t.net_pnl
        s["funding"] += t.funding_pnl
        if t.net_pnl > 0:
            s["wins"] += 1
        if t.exit_reason.value == "liquidated":
            s["liqs"] += 1

    click.echo("\n  Exchange Pairs (DEX/CEX)")
    click.echo(f"  {'-' * 65}")
    click.echo(f"  {'Pair':<22} {'Trd':>4} {'Win%':>5} {'PnL':>9} {'Fund':>8} {'Liqs':>5}")
    click.echo(f"  {'-' * 65}")
    for pair, s in sorted(pair_stats.items(), key=lambda x: x[1]["pnl"], reverse=True):
        wr = 100 * s["wins"] / s["trades"] if s["trades"] > 0 else 0
        click.echo(f"  {pair:<22} {s['trades']:>4} {wr:>5.1f} ${s['pnl']:>8.2f} ${s['funding']:>7.2f} {s['liqs']:>5}")


# Symbol Breakdown


def _print_symbol_breakdown(result: BacktestResult) -> None:
    sym_stats: dict[str, dict] = defaultdict(
        lambda: {
            "trades": 0,
            "pnl": Decimal(0),
            "funding": Decimal(0),
            "basis": Decimal(0),
            "liqs": 0,
            "total_hold": Decimal(0),
            "pairs": set(),
        }
    )

    for t in result.trades:
        s = sym_stats[t.symbol.value]
        s["trades"] += 1
        s["pnl"] += t.net_pnl
        s["funding"] += t.funding_pnl
        s["basis"] += t.basis_pnl
        s["total_hold"] += t.hold_hours
        s["pairs"].add(f"{t.short_exchange}/{t.long_exchange}")
        if t.exit_reason.value == "liquidated":
            s["liqs"] += 1

    sorted_syms = sorted(sym_stats.items(), key=lambda x: x[1]["pnl"], reverse=True)

    click.echo("\n  Symbol Breakdown (by PnL)")
    click.echo(f"  {'-' * 85}")
    click.echo(
        f"  {'Symbol':<14} {'Trd':>3} {'PnL':>9} {'Fund':>8} {'Basis':>8} {'AvgH':>5} {'Liq':>3} {'%Tot':>5} {'Pairs'}"
    )
    click.echo(f"  {'-' * 85}")
    for sym, s in sorted_syms:
        avg_h = s["total_hold"] / s["trades"] if s["trades"] > 0 else 0
        pct = _pct(s["pnl"], result.total_pnl)
        pairs_str = ", ".join(sorted(s["pairs"]))
        click.echo(
            f"  {sym:<14} {s['trades']:>3} ${s['pnl']:>8.2f} ${s['funding']:>7.2f}"
            f" ${s['basis']:>7.2f} {avg_h:>5.0f}h {s['liqs']:>3} {pct:>5}%"
            f" {pairs_str}"
        )


# Exit Reasons


def _print_exit_analysis(result: BacktestResult) -> None:
    reason_stats: dict[str, dict] = defaultdict(
        lambda: {
            "trades": 0,
            "pnl": Decimal(0),
            "wins": 0,
            "avg_hold": Decimal(0),
        }
    )

    for t in result.trades:
        key = t.exit_reason.value
        s = reason_stats[key]
        s["trades"] += 1
        s["pnl"] += t.net_pnl
        s["avg_hold"] += t.hold_hours
        if t.net_pnl > 0:
            s["wins"] += 1

    click.echo("\n  Exit Reasons")
    click.echo(f"  {'-' * 55}")
    click.echo(f"  {'Reason':<22} {'Trd':>4} {'Win%':>5} {'PnL':>10} {'AvgH':>6}")
    click.echo(f"  {'-' * 55}")
    for reason, s in sorted(reason_stats.items(), key=lambda x: x[1]["pnl"], reverse=True):
        wr = 100 * s["wins"] / s["trades"] if s["trades"] > 0 else 0
        avg_h = s["avg_hold"] / s["trades"] if s["trades"] > 0 else 0
        click.echo(f"  {reason:<22} {s['trades']:>4} {wr:>5.1f} ${s['pnl']:>9.2f} {avg_h:>5.0f}h")


# Trade Log


def _print_trade_table(result: BacktestResult) -> None:
    click.echo("\n  Trade Log")
    click.echo(f"  {'-' * 115}")
    click.echo(
        f"  {'Symbol':<13} {'Open':>10} {'Close':>10} {'Hrs':>4}"
        f" {'PnL':>8} {'Fund':>7} {'Basis':>7}"
        f" {'Score':>5} {'APR%':>5} {'Pair':>15} {'Reason'}"
    )
    click.echo(f"  {'-' * 115}")
    for t in result.trades:
        pair = f"{t.short_exchange}/{t.long_exchange}"
        opened = t.opened_at.strftime("%m-%d %H:%M")
        closed = t.closed_at.strftime("%m-%d %H:%M")
        click.echo(
            f"  {t.symbol.value:<13}"
            f" {opened:>10}"
            f" {closed:>10}"
            f" {t.hold_hours:>4.0f}"
            f" ${t.net_pnl:>7.2f}"
            f" ${t.funding_pnl:>6.2f}"
            f" ${t.basis_pnl:>6.2f}"
            f" {t.entry_score:>5.2f}"
            f" {t.entry_apr:>5.0f}%"
            f" {pair:>15}"
            f" {t.exit_reason.value}"
        )


# Helpers


def _pct(part: Decimal, total: Decimal) -> str:
    if total == 0:
        return "0"
    return f"{float(part / total * 100):.0f}"
