"""Multi-hop pathfinder for the treasury rail graph."""

from __future__ import annotations

import heapq
from collections.abc import Iterable
from decimal import Decimal
from typing import NamedTuple

from treasury.domain.policy import RailQuote, RailTable


# Latency-to-cost coefficient: 1 second = 1 bp = 0.0001 fee_pct equivalent.
# Picked so a 15-min slow path ~ a 90-bp fast path; tune per pathfinder call if
# a deployment cares less about latency.
LATENCY_WEIGHT_DEFAULT = Decimal("0.0001")


class PathStep(NamedTuple):
    """One hop in a cheapest-path solution."""

    venue: str
    currency: str
    via: RailQuote  # the edge taken from the previous step to here


def find_cheapest_path(
    *,
    source_venue: str,
    source_currency: str,
    dest_venue: str,
    dest_currency: str,
    table: RailTable,
    latency_weight: Decimal = LATENCY_WEIGHT_DEFAULT,
) -> list[RailQuote]:
    """Cheapest sequence of edges from ``(source_venue, source_currency)`` to ``(dest_venue,
    dest_currency)``. Empty list = no path exists.
    """
    src_node = (source_venue, source_currency)
    dst_node = (dest_venue, dest_currency)
    if src_node == dst_node:
        return []  # already there, no edges needed

    # Adjacency: precompute neighbours per node for the available edges. Skip
    # unavailable so the pathfinder cannot pick parked rails.
    adjacency: dict[tuple[str, str], list[RailQuote]] = {}
    for edge in table.all_edges():
        if not edge.available:
            continue
        adjacency.setdefault((edge.source, edge.src_currency), []).append(edge)

    # Heap entries: (cost, counter, current_node, parent_edge_chain). counter
    # is a tiebreaker so heapq doesn't try to compare RailQuotes when costs
    # tie.
    counter = 0
    heap: list[tuple[Decimal, int, tuple[str, str], tuple[RailQuote, ...]]] = [
        (Decimal(0), counter, src_node, ()),
    ]
    visited: set[tuple[str, str]] = set()

    while heap:
        cost, _, node, chain = heapq.heappop(heap)
        if node in visited:
            continue
        visited.add(node)
        if node == dst_node:
            return list(chain)
        for edge in adjacency.get(node, ()):
            next_node = (edge.dest, edge.dst_currency)
            if next_node in visited:
                continue
            edge_cost = edge.fee_pct + Decimal(str(edge.latency_s)) * latency_weight
            counter += 1
            heapq.heappush(heap, (cost + edge_cost, counter, next_node, (*chain, edge)))
    return []


def edge_chain_endpoints(chain: Iterable[RailQuote]) -> list[tuple[str, str]]:
    """Helper: turn an edge sequence into the list of visited ``(venue, currency)`` nodes (length =
    len(chain) + 1). Used by tests and by the orchestrator to log the plan readably.
    """
    nodes: list[tuple[str, str]] = []
    first = True
    for e in chain:
        if first:
            nodes.append((e.source, e.src_currency))
            first = False
        nodes.append((e.dest, e.dst_currency))
    return nodes
