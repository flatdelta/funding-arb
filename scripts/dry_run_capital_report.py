"""Is capital-constrained dry_run behaving like live yet?

Three things, per mode and window.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import subprocess
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal


PG_CONTAINER = "deployment-postgres-1"
DATABASES = {"live": "funding_bot_live", "dry_run": "funding_bot_dry_run"}
VICTORIA_LOGS = "http://127.0.0.1:9428/select/logsql/query"
TOLERANCE = Decimal("0.20")


def psql(db: str, sql: str) -> list[dict[str, str]]:
    out = subprocess.run(
        ["docker", "exec", PG_CONTAINER, "psql", "-U", "funding_bot", "-d", db, "--csv", "-c", sql],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return list(csv.DictReader(io.StringIO(out)))


def logsql(query: str) -> list[dict[str, str]]:
    data = urllib.parse.urlencode({"query": query}).encode()
    with urllib.request.urlopen(urllib.request.Request(VICTORIA_LOGS, data=data), timeout=60) as response:
        return [json.loads(line) for line in response.read().decode().splitlines() if line.strip()]


def occupancy(db: str, start: date, end: date) -> tuple[Decimal, int, int]:
    """(mean, max, samples) concurrent open positions, sampled hourly."""
    rows = psql(
        db,
        "SELECT count(*) AS n FROM generate_series("
        f"  '{start}'::timestamptz, '{end}'::timestamptz, interval '1 hour') AS s(t) "
        "LEFT JOIN positions p ON p.opened_at <= s.t AND (p.closed_at IS NULL OR p.closed_at > s.t) "
        "GROUP BY s.t ORDER BY s.t",
    )
    counts = [int(r["n"]) for r in rows]
    if not counts:
        return Decimal(0), 0, 0
    return Decimal(sum(counts)) / Decimal(len(counts)), max(counts), len(counts)


def margin_refusals(db: str, start: date, end: date) -> dict[str, int]:
    rows = psql(
        db,
        "SELECT rejection, count(*) AS n FROM entry_rejections "
        f"WHERE created_at BETWEEN '{start}' AND '{end}' "
        "AND rejection IN ('unsafe_margin', 'margin_insufficient') GROUP BY 1",
    )
    return {r["rejection"]: int(r["n"]) for r in rows}


def transfers(mode: str, start: date, end: date) -> tuple[int, Decimal]:
    if mode == "live":
        rows = psql(
            DATABASES["live"],
            "SELECT count(*) AS n, coalesce(sum(coalesce(fee, 0) "
            "+ greatest(amount - coalesce(observed_amount, amount), 0)), 0) AS cost "
            f"FROM treasury_transfers WHERE state = 'settled' AND created_at BETWEEN '{start}' AND '{end}'",
        )
        return int(rows[0]["n"]), Decimal(rows[0]["cost"])
    settled = logsql(
        f'_time:[{start}T00:00:00Z, {end}T00:00:00Z] _stream:{{compose_project="dry_run"}} "simulated_funding_settled"'
    )
    planned = logsql(
        f'_time:[{start}T00:00:00Z, {end}T00:00:00Z] _stream:{{compose_project="dry_run"}} "simulated_funding_planned" '
        "| fields sent, lands"
    )
    cost = sum((Decimal(p["sent"]) - Decimal(p["lands"]) for p in planned if p.get("sent")), Decimal(0))
    return len(settled), cost


def _verdict(dry: Decimal, live: Decimal) -> str:
    if live == 0:
        return "live had none"
    gap = (dry - live) / live
    return f"{gap:+.0%} {'PASS' if abs(gap) <= TOLERANCE else 'FAIL'}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 8, 4))
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now().date())
    parser.add_argument("--live-end", type=date.fromisoformat, default=date(2026, 8, 27), help="live stopped 08-26")
    args = parser.parse_args()

    print(f"== occupancy, hourly samples ==\n{'mode':8} {'window':24} {'mean':>6} {'max':>4} {'samples':>8}")
    stats = {}
    for mode, end in (("live", args.live_end), ("dry_run", args.end)):
        mean, peak, samples = occupancy(DATABASES[mode], args.start, end)
        stats[mode] = (mean, peak)
        print(f"{mode:8} {f'{args.start}..{end}':24} {mean:6.2f} {peak:4} {samples:8}")
    print(f"\ndry_run vs live, mean occupancy: {_verdict(stats['dry_run'][0], stats['live'][0])}")

    print(f"\n== margin refusals ==\n{'mode':8} {'unsafe_margin':>14} {'margin_insufficient':>20} {'total':>7}")
    totals = {}
    for mode, end in (("live", args.live_end), ("dry_run", args.end)):
        counts = margin_refusals(DATABASES[mode], args.start, end)
        total = sum(counts.values())
        totals[mode] = Decimal(total)
        print(f"{mode:8} {counts.get('unsafe_margin', 0):14} {counts.get('margin_insufficient', 0):20} {total:7}")
    print(f"\ndry_run vs live, refusals: {_verdict(totals['dry_run'], totals['live'])}")
    print("note: `unsafe_margin` rows only exist from the release that journals them;")
    print("      live's August was never journalled, so its column reads 0 by construction.")

    print(f"\n== transfers ==\n{'mode':8} {'count':>6} {'cost $':>9} {'per transfer $':>15}")
    for mode, end in (("live", args.live_end), ("dry_run", args.end)):
        count, cost = transfers(mode, args.start, end)
        per = cost / count if count else Decimal(0)
        print(f"{mode:8} {count:6} {cost:9.2f} {per:15.2f}")


if __name__ == "__main__":
    main()
