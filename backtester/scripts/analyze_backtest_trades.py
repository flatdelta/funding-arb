"""analyze_backtest_trades.py

Usage:
    python analyze_backtest_trades.py trades.csv [settling.json]
    python analyze_backtest_trades.py trades.csv --exclude-liquidated
    python analyze_backtest_trades.py trades.csv settling.json --exclude-liquidated

The --exclude-liquidated flag drops every trade with exit_reason=liquidated and reruns the entire
analysis on the remaining set. This isolates "funding-arb-only PnL" from the high-volatility
spike-and-liquidate pattern that the backtester models more optimistically than live execution
(slippage at liquidation fill, slippage at close-other-leg, funding-tick timing relative to
liquidation moment, partial-fill / resubmit behaviour).

What it computes

1. Headline numbers (recap):
       PnL, trade count, win rate, avg/median hold, avg entry APR

2. Concentration (where did the PnL come from):
       Top 5 / 10 / 20 symbols by net_pnl contribution
       Top exchange pairs by PnL share

Interpretation guide

    bounds spread < 15% of total PnL  -> sweep validated, scale ok
    spread 15-40%                     -> small re-sweep around winner
    spread > 40%                      -> structural problem, re-sweep
                                          full universe before any scale
"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import orjson

SETTLING_2026_04_28: frozenset[str] = frozenset({
    "1INCHUSDT", "42USDT", "AFEEUSDT", "AIUSDT", "ALGOUSDT", "ALICEUSDT",
    "ARKMUSDT", "ARTXUSDT", "BANDUSDT", "BIGTIMEUSDT", "BLASTUSDT", "BLZUSDT",
    "BOBUSDT", "C98USDT", "CFXUSDT", "COMMONUSDT", "COMPUSDT", "CUDISUSDT",
    "DAMUSDT", "DEGOUSDT", "EOSUSDT", "FTMUSDT", "GALUSDT", "GASUSDT",
    "GOOGUSDT", "GRTUSDT", "IDUSDT", "IMXUSDT", "IOSTUSDT", "IOUSDT",
    "JANITORUSDT", "KAVAUSDT", "KNCUSDT", "LINAUSDT", "LOOMUSDT", "LRCUSDT",
    "MANAUSDT", "MANTAUSDT", "MASKUSDT", "MATICUSDT", "MBLUSDT", "MEMESUSDT",
    "MINAUSDT", "MKRUSDT", "MTLUSDT", "NBUSDT", "NFPUSDT", "NMRUSDT",
    "OWLUSDT", "PEOPLEUSDT", "PERPUSDT", "PORT3USDT", "RIFUSDT", "RLCUSDT",
    "RLSUSDT", "RUNEUSDT", "RVVUSDT", "SBETUSDT", "SENTISUSDT", "SFPUSDT",
    "SKLUSDT", "SXPUSDT", "TRUUSDT", "VETUSDT", "VINEUSDT", "WARDUSDT",
    "WHITEWHALEUSDT", "WIFUSDT", "WOOUSDT", "ZBTUSDT", "ZRCUSDT", "ZRXUSDT",
})

HIGH_APR_THRESHOLD = Decimal("200")
SHORT_HOLD_HOURS = Decimal("12")


def _load_trades(path: Path) -> list[dict]:
    out = []
    with path.open() as f:
        reader = csv.DictReader(f)
        for row in reader:
            out.append({
                "symbol": row["symbol"],
                "long_exchange": row["long_exchange"],
                "short_exchange": row["short_exchange"],
                "opened_at": datetime.fromisoformat(row["opened_at"]),
                "closed_at": datetime.fromisoformat(row["closed_at"]),
                "hold_hours": Decimal(row["hold_hours"]),
                "entry_apr": Decimal(row["entry_apr"]),
                "funding_pnl": Decimal(row["funding_pnl"]),
                "basis_pnl": Decimal(row["basis_pnl"]),
                "total_fees": Decimal(row["total_fees"]),
                "net_pnl": Decimal(row["net_pnl"]),
                "exit_reason": row["exit_reason"],
            })
    return out


def _load_settling_override(path: Path) -> frozenset[str]:
    data = orjson.loads(path.read_bytes())
    if isinstance(data, list):
        return frozenset(s.upper() for s in data)
    if isinstance(data, dict) and "symbols" in data:
        return frozenset(s.upper() for s in data["symbols"])
    raise ValueError(f"Unrecognised JSON structure in {path}")


def _pct(part: Decimal, whole: Decimal) -> str:
    if whole == 0:
        return "n/a"
    return f"{(part / whole) * 100:.1f}%"


def _h1_summary(trades: list[dict]) -> None:
    print("=" * 78)
    print("HEADLINE")
    print("=" * 78)
    n = len(trades)
    if n == 0:
        print("  no trades")
        return
    pnl = sum((t["net_pnl"] for t in trades), Decimal(0))
    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    avg_hold = sum((t["hold_hours"] for t in trades), Decimal(0)) / n
    holds_sorted = sorted(t["hold_hours"] for t in trades)
    median_hold = holds_sorted[n // 2]
    avg_apr = sum((t["entry_apr"] for t in trades), Decimal(0)) / n
    print(f"  trades            {n}")
    print(f"  net PnL           ${pnl:.2f}")
    print(f"  win rate          {wins}/{n} = {wins / n * 100:.1f}%")
    print(f"  avg hold hours    {avg_hold:.2f}")
    print(f"  median hold hours {median_hold:.2f}")
    print(f"  avg entry APR     {avg_apr:.1f}%")
    print()


def _h2_concentration(trades: list[dict]) -> None:
    print("=" * 78)
    print("CONCENTRATION -- where the PnL came from")
    print("=" * 78)
    pnl_by_symbol: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    count_by_symbol: dict[str, int] = defaultdict(int)
    for t in trades:
        pnl_by_symbol[t["symbol"]] += t["net_pnl"]
        count_by_symbol[t["symbol"]] += 1

    total_pnl = sum(pnl_by_symbol.values(), Decimal(0))
    if total_pnl == 0:
        print("  zero total PnL")
        print()
        return

    top = sorted(pnl_by_symbol.items(), key=lambda kv: kv[1], reverse=True)
    cum = Decimal(0)
    print(f"  Top 20 symbols by PnL contribution (of ${total_pnl:.2f}):")
    print(f"  {'rank':>4} {'symbol':<16} {'trades':>6} {'pnl':>10} {'%':>6} {'cumul%':>7}")
    for i, (sym, p) in enumerate(top[:20], start=1):
        cum += p
        share = _pct(p, total_pnl)
        cum_share = _pct(cum, total_pnl)
        print(f"  {i:>4} {sym:<16} {count_by_symbol[sym]:>6} ${p:>8.2f} {share:>6} {cum_share:>7}")

    n = len(top)
    top5 = sum((p for _, p in top[:5]), Decimal(0))
    top10 = sum((p for _, p in top[:10]), Decimal(0))
    top20 = sum((p for _, p in top[:20]), Decimal(0))
    print()
    print(f"  unique symbols traded: {n}")
    print(f"  Top  5: {_pct(top5, total_pnl)} of PnL")
    print(f"  Top 10: {_pct(top10, total_pnl)} of PnL")
    print(f"  Top 20: {_pct(top20, total_pnl)} of PnL")
    print()


def _h3_risk_buckets(trades: list[dict], settling: frozenset[str]) -> Decimal:
    print("=" * 78)
    print("RISK BUCKETS -- proxies for trades the new code would block")
    print("=" * 78)
    total_pnl = sum((t["net_pnl"] for t in trades), Decimal(0))
    if total_pnl == 0:
        print("  zero total PnL")
        print()
        return Decimal(0)

    a = [t for t in trades if t["symbol"].upper() in settling]
    b = [t for t in trades if t["entry_apr"] > HIGH_APR_THRESHOLD]
    c = [t for t in trades if t["hold_hours"] < SHORT_HOLD_HOURS]
    bc = [t for t in trades if t["entry_apr"] > HIGH_APR_THRESHOLD and t["hold_hours"] < SHORT_HOLD_HOURS]

    def _bucket(label: str, items: list[dict]) -> None:
        n = len(items)
        if n == 0:
            print(f"  {label:<48} 0 trades")
            return
        p = sum((t["net_pnl"] for t in items), Decimal(0))
        avg_apr = sum((t["entry_apr"] for t in items), Decimal(0)) / n
        avg_hold = sum((t["hold_hours"] for t in items), Decimal(0)) / n
        print(
            f"  {label:<48} "
            f"{n:>4} trades  "
            f"${p:>9.2f} ({_pct(p, total_pnl)})  "
            f"avg_apr={avg_apr:.0f}%  "
            f"avg_hold={avg_hold:.1f}h"
        )

    print(f"  total trades: {len(trades)},  total PnL: ${total_pnl:.2f}")
    print()
    _bucket("(a) currently SETTLING/PENDING on Aster", a)
    _bucket(f"(b) entry_apr > {HIGH_APR_THRESHOLD}%", b)
    _bucket(f"(c) hold_hours < {SHORT_HOLD_HOURS}h", c)
    _bucket("(b AND c) high APR + short hold", bc)
    print()

    # Bounds
    pnl_a = sum((t["net_pnl"] for t in a), Decimal(0))
    union_abc_pnl = Decimal(0)
    seen_ids = set()  # trade dict identity by (symbol, opened_at)
    for bucket in (a, b, c):
        for t in bucket:
            key = (t["symbol"], t["opened_at"])
            if key in seen_ids:
                continue
            seen_ids.add(key)
            union_abc_pnl += t["net_pnl"]

    upper_safe_pnl = total_pnl - pnl_a
    lower_safe_pnl = total_pnl - union_abc_pnl

    print(f"  UPPER bound on safe PnL  (subtract only bucket a)    ${upper_safe_pnl:.2f}")
    print(f"  LOWER bound on safe PnL  (subtract a UNION b UNION c) ${lower_safe_pnl:.2f}")
    print()

    spread = upper_safe_pnl - lower_safe_pnl
    spread_pct = (spread / total_pnl) * 100 if total_pnl != 0 else Decimal(0)
    haircut_upper = (pnl_a / total_pnl) * 100 if total_pnl != 0 else Decimal(0)
    haircut_lower = (union_abc_pnl / total_pnl) * 100 if total_pnl != 0 else Decimal(0)

    print(f"  haircut UPPER: {haircut_upper:.1f}%   haircut LOWER: {haircut_lower:.1f}%")
    print(f"  bounds spread: {spread_pct:.1f}% of total PnL")
    print()

    print("INTERPRETATION:")
    if haircut_upper < 15 and spread_pct < 15:
        print("  -> Sweep results validated. Scale at planned target is reasonable.")
    elif haircut_upper < 40 and spread_pct < 40:
        print("  -> Significant haircut. Run a small re-sweep (~50 configs) around")
        print("     the current winner before scaling beyond 2x.")
    else:
        print("  -> Large structural haircut. The sweep heavily relies on trades the")
        print("     live bot would now reject. Recommend full re-sweep on patched")
        print("     backtester before any scaling decision.")
    print()
    return total_pnl


def _h4_exit_reasons(trades: list[dict]) -> None:
    print("=" * 78)
    print("EXIT REASONS")
    print("=" * 78)
    by_reason: dict[str, list[Decimal]] = defaultdict(list)
    for t in trades:
        by_reason[t["exit_reason"]].append(t["net_pnl"])
    print(f"  {'reason':<24} {'count':>6} {'pnl':>10} {'avg':>8}")
    for reason, pnls in sorted(by_reason.items(), key=lambda kv: -sum(kv[1])):
        n = len(pnls)
        s = sum(pnls, Decimal(0))
        avg = s / n if n else Decimal(0)
        print(f"  {reason:<24} {n:>6} ${s:>8.2f} ${avg:>7.2f}")
    print()


def _h5_apr_distribution(trades: list[dict]) -> None:
    print("=" * 78)
    print("ENTRY APR DISTRIBUTION")
    print("=" * 78)
    if not trades:
        return
    aprs = sorted(t["entry_apr"] for t in trades)
    n = len(aprs)
    print(f"  p25:  {aprs[n // 4]:.0f}%")
    print(f"  p50:  {aprs[n // 2]:.0f}%")
    print(f"  p75:  {aprs[3 * n // 4]:.0f}%")
    print(f"  p90:  {aprs[9 * n // 10]:.0f}%")
    print(f"  p95:  {aprs[19 * n // 20]:.0f}%")
    print(f"  max:  {aprs[-1]:.0f}%")
    buckets = [(50, 100), (100, 200), (200, 500), (500, 1000), (1000, None)]
    for lo, hi in buckets:
        if hi is None:
            sel = [t for t in trades if t["entry_apr"] >= lo]
            label = f"  >={lo}%        "
        else:
            sel = [t for t in trades if lo <= t["entry_apr"] < hi]
            label = f"  {lo}-{hi}%      "
        if sel:
            p = sum((t["net_pnl"] for t in sel), Decimal(0))
            print(f"{label:<18} {len(sel):>4} trades  ${p:>9.2f}")
    print()


def _print_liquidation_block(trades: list[dict]) -> None:
    """Standalone block: how concentrated PnL is in liquidated exits."""
    print("=" * 78)
    print("LIQUIDATION EXPOSURE")
    print("=" * 78)
    total_pnl = sum((t["net_pnl"] for t in trades), Decimal(0))
    if total_pnl == 0:
        print("  zero total PnL")
        print()
        return

    liq = [t for t in trades if t["exit_reason"] == "liquidated"]
    n_liq = len(liq)
    if n_liq == 0:
        print("  no liquidations in this run")
        print()
        return

    liq_pnl = sum((t["net_pnl"] for t in liq), Decimal(0))
    liq_avg = liq_pnl / n_liq
    liq_winners = sum(1 for t in liq if t["net_pnl"] > 0)
    liq_losers = sum(1 for t in liq if t["net_pnl"] < 0)
    avg_apr = sum((t["entry_apr"] for t in liq), Decimal(0)) / n_liq
    avg_hold = sum((t["hold_hours"] for t in liq), Decimal(0)) / n_liq

    print(f"  liquidated trades:        {n_liq} of {len(trades)} ({_pct(Decimal(n_liq), Decimal(len(trades)))})")
    print(f"  liquidated PnL:           ${liq_pnl:.2f} ({_pct(liq_pnl, total_pnl)} of total)")
    print(f"  avg PnL per liquidation:  ${liq_avg:.2f}")
    print(f"  win/loss split:           {liq_winners} positive, {liq_losers} negative")
    print(f"  avg entry APR:            {avg_apr:.0f}%")
    print(f"  avg hold hours:           {avg_hold:.2f}h")
    print()
    print("  PnL after halving liquidation contribution (rough live-frictions estimate):")
    print(f"    ${(total_pnl - liq_pnl / 2):.2f}  ({_pct(total_pnl - liq_pnl / 2, total_pnl)} of headline)")
    print("  PnL with liquidation contribution zeroed out (worst case):")
    print(f"    ${(total_pnl - liq_pnl):.2f}  ({_pct(total_pnl - liq_pnl, total_pnl)} of headline)")
    print()


def _print_pnl_decomposition(trades: list[dict]) -> None:
    """Funding vs basis split - what kind of strategy is this actually."""
    print("=" * 78)
    print("FUNDING vs BASIS DECOMPOSITION")
    print("=" * 78)
    if not trades:
        print("  no trades")
        print()
        return

    total_funding = sum((t["funding_pnl"] for t in trades), Decimal(0))
    total_basis = sum((t["basis_pnl"] for t in trades), Decimal(0))
    total_fees = sum((t["total_fees"] for t in trades), Decimal(0))
    total_net = sum((t["net_pnl"] for t in trades), Decimal(0))

    # Use abs(net) so percentages still mean something when net is small but
    # components are large in opposite directions.
    base = abs(total_net) if total_net != 0 else Decimal(1)
    print(f"  total funding income      ${total_funding:>10.2f}  ({total_funding / base * 100:>6.1f}% of |net|)")
    print(f"  total basis PnL           ${total_basis:>10.2f}  ({total_basis / base * 100:>6.1f}% of |net|)")
    print(f"  total fees                ${-total_fees:>10.2f}  ({-total_fees / base * 100:>6.1f}% of |net|)")
    print("  ---")
    print(f"  net PnL                   ${total_net:>10.2f}")
    print()

    # Per-symbol decomposition: which symbols are basis-driven vs funding-driven?
    by_symbol: dict[str, dict] = defaultdict(lambda: {
        "trades": 0, "funding": Decimal(0), "basis": Decimal(0), "net": Decimal(0)
    })
    for t in trades:
        s = by_symbol[t["symbol"]]
        s["trades"] += 1
        s["funding"] += t["funding_pnl"]
        s["basis"] += t["basis_pnl"]
        s["net"] += t["net_pnl"]

    # Classification: if a symbol's net PnL came >70% from one component,
    # bucket it. Mixed = neither dominates.
    funding_driven_pnl = Decimal(0)
    basis_driven_pnl = Decimal(0)
    mixed_pnl = Decimal(0)
    funding_driven_count = 0
    basis_driven_count = 0
    mixed_count = 0

    for sym, s in by_symbol.items():
        if abs(s["net"]) < Decimal(5):
            continue
        # Use abs of components (basis can be negative on losers)
        f = s["funding"]
        b = s["basis"]
        denom = abs(f) + abs(b)
        if denom == 0:
            continue
        funding_share = abs(f) / denom
        if funding_share > Decimal("0.7"):
            funding_driven_pnl += s["net"]
            funding_driven_count += 1
        elif funding_share < Decimal("0.3"):
            basis_driven_pnl += s["net"]
            basis_driven_count += 1
        else:
            mixed_pnl += s["net"]
            mixed_count += 1

    print("  Per-symbol classification (symbols with |net| >= $5):")
    print(f"    funding-driven (>70% from funding):  {funding_driven_count} syms, ${funding_driven_pnl:.2f}")
    print(f"    mixed (30-70% funding):              {mixed_count} syms, ${mixed_pnl:.2f}")
    print(f"    basis-driven  (<30% from funding):   {basis_driven_count} syms, ${basis_driven_pnl:.2f}")
    print()

    # Top symbols by each category
    funding_top = sorted(by_symbol.items(), key=lambda kv: -kv[1]["funding"])[:10]
    basis_top = sorted(by_symbol.items(), key=lambda kv: -kv[1]["basis"])[:10]

    print("  Top 10 symbols by funding income:")
    print(f"    {'symbol':<14} {'trades':>6} {'funding':>10} {'basis':>10} {'net':>10}")
    for sym, s in funding_top:
        if s["funding"] <= 0:
            continue
        print(f"    {sym:<14} {s['trades']:>6} ${s['funding']:>8.2f} ${s['basis']:>8.2f} ${s['net']:>8.2f}")
    print()
    print("  Top 10 symbols by basis PnL:")
    print(f"    {'symbol':<14} {'trades':>6} {'funding':>10} {'basis':>10} {'net':>10}")
    for sym, s in basis_top:
        if s["basis"] <= 0:
            continue
        print(f"    {sym:<14} {s['trades']:>6} ${s['funding']:>8.2f} ${s['basis']:>8.2f} ${s['net']:>8.2f}")
    print()


def _filter_excluding_liquidated(trades: list[dict]) -> list[dict]:
    return [t for t in trades if t["exit_reason"] != "liquidated"]


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)

    exclude_liquidated = False
    if "--exclude-liquidated" in args:
        exclude_liquidated = True
        args.remove("--exclude-liquidated")

    if not args:
        print("trades.csv path required")
        sys.exit(1)

    trades_path = Path(args[0])
    if not trades_path.exists():
        print(f"trades CSV not found: {trades_path}")
        sys.exit(2)

    if len(args) >= 2:
        settling = _load_settling_override(Path(args[1]))
        print(f"Using {len(settling)} SETTLING symbols from {args[1]}")
    else:
        settling = SETTLING_2026_04_28
        print(f"Using bundled 2026-04-28 SETTLING list ({len(settling)} symbols)")

    if exclude_liquidated:
        print("MODE: --exclude-liquidated  (liquidation-exit trades dropped before all metrics)")
    print()

    trades = _load_trades(trades_path)
    if exclude_liquidated:
        before = len(trades)
        trades = _filter_excluding_liquidated(trades)
        print(f"Dropped {before - len(trades)} liquidation trades; analysing {len(trades)} non-liquidation trades.\n")

    _h1_summary(trades)
    _h2_concentration(trades)
    _h3_risk_buckets(trades, settling)
    _print_pnl_decomposition(trades)
    _h4_exit_reasons(trades)
    _print_liquidation_block(trades) if not exclude_liquidated else None
    _h5_apr_distribution(trades)


if __name__ == "__main__":
    main()
