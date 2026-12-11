"""Sweep reporting - console output + config export."""

from __future__ import annotations

import click

from backtester.sweep.config_generator import config_to_params, save_top_configs
from backtester.sweep.runner import SweepResult


def print_sweep_summary(
    results: list[SweepResult],
    *,
    top_n: int = 20,
    base_raw: dict | None = None,
    save_configs: int = 5,
) -> None:
    """Print top N sweep results and optionally save top configs as JSON."""
    if not results:
        click.echo("No results.")
        return

    profitable = [r for r in results if r.result.total_pnl > 0]
    total = len(results)

    click.echo()
    click.echo("=" * 130)
    click.echo(
        f"  Sweep Results: {total} configs, {len(profitable)} profitable ({100 * len(profitable) / total:.0f}%)"
    )
    click.echo("=" * 130)

    pnls = [float(r.result.total_pnl) for r in results]
    click.echo(f"  Best PnL:    ${max(pnls):>8.2f}")
    click.echo(f"  Median PnL:  ${sorted(pnls)[len(pnls) // 2]:>8.2f}")
    click.echo(f"  Worst PnL:   ${min(pnls):>8.2f}")
    click.echo("-" * 130)

    show = results[:top_n]
    click.echo()
    click.echo(f"  Top {len(show)} configs:")
    click.echo()

    header = (
        f"  {'#':>3} {'PnL':>8} {'Trd':>4} {'Win%':>5} {'Mo%':>6} "
        f"| {'APR':>4} {'Stab':>5} {'Scr':>4} {'MxP':>3} {'Lev':>3} "
        f"| {'Bld':>3} {'MxD':>3} {'HAPR':>4} {'Inv':>3} {'Opp':>4} "
        f"| {'wP':>5} {'wB':>5} {'wM':>5} {'wE':>5} "
        f"| {'Exchanges':>20}"
    )
    click.echo(header)
    click.echo("  " + "-" * (len(header) - 2))

    for i, r in enumerate(show, 1):
        p = config_to_params(r.config)
        res = r.result
        line = (
            f"  {i:>3} ${res.total_pnl:>7.2f} {res.total_trades:>4} "
            f"{100 * float(res.win_rate):>5.1f} {float(res.monthly_return_pct):>6.1f} "
            f"| {p['min_apr_3d']:>4.0f} {p['stability_3d']:>5.2f} {p['min_score']:>4.2f} "
            f"{p['max_pos']:>3} {p['leverage']:>3.0f} "
            f"| {p['bleed_hold_h']:>3.0f} {p['max_hold_d']:>3.0f} {p['min_hold_apr']:>4.0f} "
            f"{p['inv_grace_h']:>3.0f} {p['opp_cost']:>4.1f} "
            f"| {p['w_persist']:>5.2f} {p['w_brk']:>5.2f} {p['w_mag']:>5.2f} {p['w_penalty']:>5.2f} "
            f"| {p['exchanges']:>20}"
        )
        click.echo(line)

    click.echo()

    # Stability check
    if len(show) >= 10:
        top10_trades = [r.result.total_trades for r in show[:10]]
        if len(set(top10_trades)) <= 3:
            click.echo(f"  NOTE: Top 10 produce {min(top10_trades)}-{max(top10_trades)} trades (stable core).")
        else:
            click.echo(f"  NOTE: Top 10 trade counts vary ({min(top10_trades)}-{max(top10_trades)}).")
        click.echo()

    # Leverage breakdown in top configs
    if len(show) >= 10:
        lev_counts: dict[int, list[float]] = {}
        for r in show:
            lev = int(r.config.leverage)
            lev_counts.setdefault(lev, []).append(float(r.result.total_pnl))
        click.echo(f"  Leverage breakdown (top {len(show)}):")
        for lev in sorted(lev_counts):
            pnls_list = lev_counts[lev]
            avg = sum(pnls_list) / len(pnls_list)
            click.echo(f"    {lev}x: {len(pnls_list)} configs, avg PnL ${avg:.2f}")
        click.echo()

    # Exchange breakdown
    if len(show) >= 10:
        exchange_counts: dict[str, int] = {}
        for r in show:
            label = str(config_to_params(r.config)["exchanges"])
            exchange_counts[label] = exchange_counts.get(label, 0) + 1
        click.echo(f"  Exchange breakdown (top {len(show)}):")
        for label, count in sorted(exchange_counts.items(), key=lambda x: -x[1]):
            click.echo(f"    {label:>25}: {count}")
        click.echo()

    # Symbol concentration
    best = results[0].result
    if best.trades:
        sym_pnl: dict[str, float] = {}
        for t in best.trades:
            s = str(t.symbol)
            sym_pnl[s] = sym_pnl.get(s, 0) + float(t.net_pnl)
        top_sym = max(sym_pnl, key=lambda k: sym_pnl[k])
        top_pct = sym_pnl[top_sym] / float(best.total_pnl) * 100 if best.total_pnl else 0
        if top_pct > 40:
            click.echo(f"  WARNING: #{1} has {top_pct:.0f}% PnL from {top_sym}.")
            click.echo()

    # Save top configs
    if base_raw and save_configs > 0:
        saved = save_top_configs(results, base_raw=base_raw, top_n=save_configs)
        click.echo(f"  Saved top {len(saved)} configs to {saved[0].parent}/")
        for idx, path in enumerate(saved):
            r = results[idx]
            click.echo(f"    {path.name}: ${r.result.total_pnl:.2f} ({r.result.total_trades} trades)")
        click.echo()
