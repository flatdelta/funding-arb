"""Tests for the multi-hop pathfinder."""

from __future__ import annotations

from decimal import Decimal

from treasury.domain.pathfinder import (
    LATENCY_WEIGHT_DEFAULT,
    edge_chain_endpoints,
    find_cheapest_path,
)
from treasury.domain.policy import RailKind, RailQuote, RailTable


def _q(
    source: str,
    dest: str,
    src: str = "USDT",
    dst: str | None = None,
    *,
    fee: str = "0.001",
    latency: float = 60.0,
    kind: RailKind = RailKind.WITHDRAW,
    available: bool = True,
) -> RailQuote:
    return RailQuote(
        source=source,
        dest=dest,
        fee_pct=Decimal(fee),
        latency_s=latency,
        available=available,
        src_currency=src,
        dst_currency=dst if dst is not None else src,
        rail_kind=kind,
    )


# Direct edge


def test_pathfinder_single_hop() -> None:
    """One-edge case: direct route between source and dest."""
    table = RailTable([_q("binance", "self", "USDT")])
    chain = find_cheapest_path(
        source_venue="binance",
        source_currency="USDT",
        dest_venue="self",
        dest_currency="USDT",
        table=table,
    )
    assert len(chain) == 1
    assert chain[0].source == "binance" and chain[0].dest == "self"


def test_pathfinder_self_to_self_is_empty() -> None:
    """Source == dest -> no edges needed."""
    table = RailTable([_q("binance", "self", "USDT")])
    chain = find_cheapest_path(
        source_venue="self",
        source_currency="USDT",
        dest_venue="self",
        dest_currency="USDT",
        table=table,
    )
    assert chain == []


def test_pathfinder_no_path_returns_empty() -> None:
    """No route exists from source to dest -> empty list (not None)."""
    table = RailTable([_q("binance", "self", "USDT")])
    chain = find_cheapest_path(
        source_venue="okx",
        source_currency="USDT",
        dest_venue="self",
        dest_currency="USDT",
        table=table,
    )
    assert chain == []


# Multi-hop with swap


def test_pathfinder_binance_usdt_to_hyperliquid_usdc() -> None:
    """The core motivating case: binance USDT -> hyperliquid USDC."""
    table = RailTable(
        [
            _q("binance", "binance", "USDT", "USDC", kind=RailKind.SWAP, fee="0.0005", latency=5.0),
            _q("binance", "self", "USDC", fee="0.0001", latency=120.0),
            _q("self", "hyperliquid", "USDC", fee="0.0001", latency=120.0),
        ]
    )
    chain = find_cheapest_path(
        source_venue="binance",
        source_currency="USDT",
        dest_venue="hyperliquid",
        dest_currency="USDC",
        table=table,
    )
    assert len(chain) == 3
    endpoints = edge_chain_endpoints(chain)
    assert endpoints == [
        ("binance", "USDT"),
        ("binance", "USDC"),
        ("self", "USDC"),
        ("hyperliquid", "USDC"),
    ]


def test_pathfinder_picks_cheapest_when_multiple_paths() -> None:
    """When two paths exist, pathfinder picks the cheaper one by fee + latency*K cost."""
    table = RailTable(
        [
            # Path 1: cheap+fast
            _q("binance", "self", "USDT", fee="0.0001", latency=60.0),
            _q("self", "okx", "USDT", fee="0.0001", latency=60.0),
            # Path 2 (alternative direct edge, but expensive).
        ]
    )
    chain = find_cheapest_path(
        source_venue="binance",
        source_currency="USDT",
        dest_venue="okx",
        dest_currency="USDT",
        table=table,
    )
    endpoints = edge_chain_endpoints(chain)
    assert endpoints == [("binance", "USDT"), ("self", "USDT"), ("okx", "USDT")]


def test_pathfinder_prefers_cheap_long_path_over_expensive_short_path() -> None:
    """Latency weight rewards shorter paths but a sufficiently large fee gap can still favour a longer
    path.
    """
    table = RailTable(
        [
            # Direct 1-hop path, very expensive
            _q("a", "z", "USDT", fee="0.05", latency=5.0),
            # 3-hop path, cheap fees, modest latency
            _q("a", "b", "USDT", fee="0.001", latency=60.0),
            _q("b", "c", "USDT", fee="0.001", latency=60.0),
            _q("c", "z", "USDT", fee="0.001", latency=60.0),
        ]
    )
    chain = find_cheapest_path(
        source_venue="a", source_currency="USDT", dest_venue="z", dest_currency="USDT", table=table
    )
    assert len(chain) == 3  # the 3-hop path wins
    endpoints = edge_chain_endpoints(chain)
    assert endpoints == [("a", "USDT"), ("b", "USDT"), ("c", "USDT"), ("z", "USDT")]


# Unavailable edges


def test_pathfinder_skips_unavailable_edges() -> None:
    """available=False means the operator parked this rail (e.g. OKX withdrawals suspended)."""
    table = RailTable(
        [
            _q("binance", "self", "USDT", fee="0.0001", available=False),  # parked
            _q("binance", "okx", "USDT", fee="0.001"),
            _q("okx", "self", "USDT", fee="0.001"),
        ]
    )
    chain = find_cheapest_path(
        source_venue="binance", source_currency="USDT", dest_venue="self", dest_currency="USDT", table=table
    )
    assert len(chain) == 2  # forced via okx, not the parked direct
    assert chain[0].dest == "okx"


def test_pathfinder_no_path_when_only_route_unavailable() -> None:
    table = RailTable([_q("binance", "self", "USDT", available=False)])
    chain = find_cheapest_path(
        source_venue="binance", source_currency="USDT", dest_venue="self", dest_currency="USDT", table=table
    )
    assert chain == []


# Currency separation


def test_pathfinder_currency_separation_blocks_wrong_currency_node() -> None:
    """Visiting (binance, USDT) doesn't unlock (binance, USDC) - the only way across is a SWAP edge."""
    table = RailTable(
        [
            _q("binance", "self", "USDT"),
            _q("self", "hyperliquid", "USDC"),
            # No swap edge means USDT can't reach USDC
        ]
    )
    chain = find_cheapest_path(
        source_venue="binance",
        source_currency="USDT",
        dest_venue="hyperliquid",
        dest_currency="USDC",
        table=table,
    )
    assert chain == []


def test_pathfinder_aster_to_hl_unreachable_by_design() -> None:
    """Aster has USDT-only deposit (AstherusVault) and HL has USDC-only bridge - without swap edge
    between aster's wallets there's no path.
    """
    table = RailTable(
        [
            _q("aster", "self", "USDT"),
            _q("self", "hyperliquid", "USDC"),
            # binance has swap edge but aster doesn't
            _q("binance", "binance", "USDT", "USDC", kind=RailKind.SWAP),
        ]
    )
    chain = find_cheapest_path(
        source_venue="aster",
        source_currency="USDT",
        dest_venue="hyperliquid",
        dest_currency="USDC",
        table=table,
    )
    assert chain == []


# Latency weight knob


def test_pathfinder_latency_weight_zero_picks_lowest_fee() -> None:
    """With latency_weight=0, cost = fee only."""
    table = RailTable(
        [
            _q("a", "z", "USDT", fee="0.001", latency=5.0),  # high fee, low latency
            _q("a", "b", "USDT", fee="0.0001", latency=600.0),
            _q("b", "z", "USDT", fee="0.0001", latency=600.0),
        ]
    )
    chain = find_cheapest_path(
        source_venue="a",
        source_currency="USDT",
        dest_venue="z",
        dest_currency="USDT",
        table=table,
        latency_weight=Decimal(0),
    )
    assert len(chain) == 2  # cheaper multi-hop wins when latency ignored


def test_pathfinder_default_latency_weight_value() -> None:
    assert Decimal("0.0001") == LATENCY_WEIGHT_DEFAULT


# edge_chain_endpoints helper


def test_edge_chain_endpoints_empty_chain() -> None:
    assert edge_chain_endpoints([]) == []


def test_pathfinder_skips_already_visited_heap_pops() -> None:
    """Dijkstra invariant: when a node is popped at its cheapest cost and added to ``visited``, later
    pops of the same node (from more expensive branches still sitting on the heap) must be skipped.
    """
    table = RailTable(
        [
            _q("a", "b", "USDT", fee="0.0001", latency=0.0),
            _q("a", "c", "USDT", fee="1.0", latency=0.0),  # expensive parallel
            _q("b", "c", "USDT", fee="0.0001", latency=0.0),
            _q("c", "z", "USDT", fee="10.0", latency=0.0),  # far dst, forces drain past dup
        ]
    )
    chain = find_cheapest_path(
        source_venue="a", source_currency="USDT", dest_venue="z", dest_currency="USDT", table=table
    )
    # Cheapest path: a -> b -> c -> z
    endpoints = edge_chain_endpoints(chain)
    assert endpoints == [("a", "USDT"), ("b", "USDT"), ("c", "USDT"), ("z", "USDT")]


def test_pathfinder_skips_visited_neighbours_in_neighbour_loop() -> None:
    """Exercises the neighbour-loop ``if next_node in visited: continue`` guard."""
    table = RailTable(
        [
            _q("a", "b", "USDT", fee="0.0001", latency=0.0),
            _q("b", "c", "USDT", fee="0.0001", latency=0.0),
            _q("c", "b", "USDT", fee="0.0001", latency=0.0),  # back-edge to visited
            _q("c", "z", "USDT", fee="0.5", latency=0.0),
        ]
    )
    chain = find_cheapest_path(
        source_venue="a", source_currency="USDT", dest_venue="z", dest_currency="USDT", table=table
    )
    endpoints = edge_chain_endpoints(chain)
    assert endpoints == [("a", "USDT"), ("b", "USDT"), ("c", "USDT"), ("z", "USDT")]


def test_edge_chain_endpoints_full_path() -> None:
    edges = [
        _q("binance", "self", "USDT"),
        _q("self", "okx", "USDT"),
    ]
    assert edge_chain_endpoints(edges) == [
        ("binance", "USDT"),
        ("self", "USDT"),
        ("okx", "USDT"),
    ]
