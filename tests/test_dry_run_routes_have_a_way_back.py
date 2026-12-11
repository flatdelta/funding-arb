"""Money the dry_run treasury sends to a venue must be able to come back."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.build_dry_run_routes import CEX_USDT, DEX_USDC, build, sinks
from treasury.domain.pathfinder import find_cheapest_path
from treasury.infrastructure.rail.routes_config import load_rail_routes


_REPO = Path(__file__).resolve().parents[1]
_SIMULATED = "SIMULATED_NO_ADDRESS"


def _live() -> dict:
    return json.loads((_REPO / "config_treasury_routes.json").read_text())


def test_no_venue_of_the_generated_table_is_a_sink() -> None:
    assert sinks(build(_live())["routes"]) == []


def test_every_simulated_venue_has_one_lane_in_and_one_lane_out() -> None:
    simulated = [r for r in build(_live())["routes"] if r.get("deposit_address") == _SIMULATED]
    live_venues = {v for r in _live()["routes"] if "source" in r for v in (r["source"], r["dest"])}

    for venue in (*DEX_USDC, *CEX_USDT):
        if venue in live_venues:
            continue  # it has real lanes; the build leaves it alone
        assert [r["dest"] for r in simulated if r["source"] == venue] in (["self"], ["binance"]), venue
        assert [r["source"] for r in simulated if r["dest"] == venue] in (["self"], ["binance"]), venue


@pytest.mark.parametrize(
    ("source", "source_currency", "dest", "dest_currency"),
    [
        ("dydx", "USDC", "bingx", "USDT"),
        ("extended", "USDC", "hyperliquid", "USDC"),
        ("apex", "USDC", "okx", "USDT"),
        ("backpack", "USDC", "mexc", "USDT"),
        ("htx", "USDT", "hyperliquid", "USDC"),
        ("htx", "USDT", "kucoin", "USDT"),
    ],
)
def test_the_planner_can_route_idle_capital_off_a_simulated_venue(
    source: str, source_currency: str, dest: str, dest_currency: str
) -> None:
    table = load_rail_routes(build(_live())).cost_table()

    path = find_cheapest_path(
        source_venue=source,
        source_currency=source_currency,
        dest_venue=dest,
        dest_currency=dest_currency,
        table=table,
    )

    assert path, f"no route {source} {source_currency} -> {dest} {dest_currency}"
    assert path[0].source == source
    assert path[-1].dest == dest


def test_a_real_exit_is_never_shadowed_by_a_simulated_one() -> None:
    """The live table is the single source of truth for real lanes: the day apex gets a proven
    withdrawal, the copy must stand down by itself.
    """
    live = _live()
    live["routes"] = [
        *live["routes"],
        {
            "source": "apex",
            "dest": "self",
            "currency": "USDC",
            "network": "ARBITRUM",
            "deposit_address": "0xreal",
            "fee_pct": "0.0",
            "fee_flat": "0.25",
            "withdrawal_limit": "2000",
            "latency_p95_s": 60,
        },
    ]

    out = [r for r in build(live)["routes"] if r.get("source") == "apex"]

    assert [r["deposit_address"] for r in out] == ["0xreal"]


def test_a_table_that_strands_capital_is_refused() -> None:
    """A venue live can pay and cannot be paid back from, and that this script does not know how to
    model: fail the build, do not ship the sink.
    """
    live = _live()
    live["routes"] = [
        *live["routes"],
        {
            "source": "binance",
            "dest": "somewhere_new",
            "currency": "USDT",
            "network": "TRC20",
            "deposit_address": "T-real",
            "fee_pct": "0.0",
            "fee_flat": "1.5",
            "withdrawal_limit": "500",
            "latency_p95_s": 180,
        },
    ]

    with pytest.raises(ValueError, match="somewhere_new"):
        build(live)
