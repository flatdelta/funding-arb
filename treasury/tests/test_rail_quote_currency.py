"""Tests for currency-aware RailQuote/RailTable lookups."""

from __future__ import annotations

from decimal import Decimal

from treasury.domain.policy import RailKind, RailQuote, RailTable
from treasury.infrastructure.rail.routes import RailRoute, RailRoutes
from treasury.infrastructure.rail.routes_config import load_rail_routes


def _q(
    source: str,
    dest: str,
    src: str = "USDT",
    dst: str | None = None,
    *,
    kind: RailKind = RailKind.WITHDRAW,
    fee: str = "0.001",
) -> RailQuote:
    return RailQuote(
        source=source,
        dest=dest,
        fee_pct=Decimal(fee),
        latency_s=60.0,
        src_currency=src,
        dst_currency=dst if dst is not None else src,
        rail_kind=kind,
    )


# RailTable currency-aware lookup


def test_rail_table_legacy_lookup_returns_any_edge() -> None:
    """Pre-B.1 callers using ``quote(source, dest)`` without currency get the first matching edge -
    covers policy.evaluate_rebalance and policy.plan_funding which don't carry currency yet.
    """
    table = RailTable([_q("binance", "self", "USDT"), _q("binance", "self", "USDC")])
    res = table.quote("binance", "self")
    assert res is not None
    assert res.source == "binance"


def test_rail_table_currency_aware_lookup_disambiguates() -> None:
    """With ``src_currency`` argument, USDT-mesh and USDC-mesh routes between the same pair are
    distinct - both retrievable.
    """
    table = RailTable([_q("binance", "self", "USDT"), _q("binance", "self", "USDC")])
    usdt = table.quote("binance", "self", src_currency="USDT")
    usdc = table.quote("binance", "self", src_currency="USDC")
    assert usdt is not None and usdt.src_currency == "USDT"
    assert usdc is not None and usdc.src_currency == "USDC"


def test_rail_table_swap_edge_distinguished_from_withdraw() -> None:
    swap = _q("binance", "binance", "USDT", "USDC", kind=RailKind.SWAP)
    table = RailTable([swap])
    assert table.quote("binance", "binance", src_currency="USDT", dst_currency="USDC", rail_kind=RailKind.SWAP) is swap


def test_rail_table_returns_none_for_unknown_edge() -> None:
    table = RailTable([_q("binance", "self", "USDT")])
    assert table.quote("aster", "self") is None
    assert table.quote("binance", "self", src_currency="EUR") is None


def test_rail_table_dst_currency_defaults_to_src() -> None:
    """``dst_currency=None`` in the lookup matches WITHDRAW edges where src==dst (the common case)."""
    table = RailTable([_q("binance", "self", "USDC")])
    assert table.quote("binance", "self", src_currency="USDC") is not None


# Iteration helpers for pathfinder


def test_rail_table_all_edges_iterates_distinct_keys() -> None:
    """``all_edges()`` returns every distinct (s,d,src,dst,kind) edge - needed by the multi-hop
    pathfinder to build its graph.
    """
    edges = [_q("binance", "self", "USDT"), _q("binance", "self", "USDC")]
    table = RailTable(edges)
    assert {e.src_currency for e in table.all_edges()} == {"USDT", "USDC"}


def test_rail_table_edges_from_filters_by_source_currency() -> None:
    """Pathfinder enumerates neighbours of ``(venue, currency)``; ``edges_from`` is the helper."""
    table = RailTable(
        [
            _q("binance", "self", "USDT"),
            _q("binance", "self", "USDC"),
            _q("binance", "binance", "USDT", "USDC", kind=RailKind.SWAP),
            _q("okx", "self", "USDT"),  # different source
        ]
    )
    usdt_neighbours = table.edges_from("binance", "USDT")
    assert len(usdt_neighbours) == 2
    dests = {(e.dest, e.dst_currency) for e in usdt_neighbours}
    assert dests == {("self", "USDT"), ("binance", "USDC")}


# RailRoute currency-aware lookup


def test_rail_routes_lookup_with_explicit_dst_currency() -> None:
    """The route() shim accepts ``dst_currency`` kwarg for SWAP edges."""
    swap_route = RailRoute(
        source="binance",
        dest="binance",
        src_currency="USDT",
        dst_currency="USDC",
        network="internal",
        deposit_address="binance-self-USDC",
        fee_pct=Decimal("0.0005"),
        withdrawal_limit=Decimal("1000"),
        latency_p95_s=5.0,
        rail_kind=RailKind.SWAP,
    )
    routes = RailRoutes([swap_route])
    found = routes.route("binance", "binance", "USDT", dst_currency="USDC", rail_kind=RailKind.SWAP)
    assert found is swap_route


def test_rail_routes_legacy_3tuple_lookup_unaffected() -> None:
    """Pre-B.1 callers using ``route(source, dest, currency)`` still find the WITHDRAW route."""
    r = RailRoute(
        source="binance",
        dest="self",
        src_currency="USDT",
        dst_currency="USDT",
        network="arbitrum",
        deposit_address="self-addr",
        fee_pct=Decimal("0.001"),
        withdrawal_limit=Decimal("1000"),
        latency_p95_s=60.0,
    )
    routes = RailRoutes([r])
    assert routes.route("binance", "self", "USDT") is r


def test_rail_route_currency_property_back_compat() -> None:
    """``route.currency`` returns src_currency for pre-B.1 callers."""
    r = RailRoute(
        source="binance",
        dest="self",
        src_currency="USDT",
        dst_currency="USDT",
        network="arbitrum",
        deposit_address="self-addr",
        fee_pct=Decimal("0.001"),
        withdrawal_limit=Decimal("1000"),
        latency_p95_s=60.0,
    )
    assert r.currency == "USDT"


# Config loader backwards-compat


def test_config_loader_accepts_legacy_currency_field() -> None:
    """Legacy entries with single ``currency: USDT`` load as src=dst=USDT, rail_kind=WITHDRAW -
    preserves the entire existing config_treasury_routes.json.
    """
    data = {
        "routes": [
            {
                "source": "binance",
                "dest": "self",
                "currency": "USDT",
                "network": "arbitrum",
                "deposit_address": "self-addr",
                "fee_pct": "0.001",
                "withdrawal_limit": "1000",
                "latency_p95_s": 60.0,
            }
        ]
    }
    routes = load_rail_routes(data)
    r = routes.route("binance", "self", "USDT")
    assert r is not None
    assert r.src_currency == "USDT"
    assert r.dst_currency == "USDT"
    assert r.rail_kind is RailKind.WITHDRAW


def test_config_loader_accepts_swap_edge_with_explicit_fields() -> None:
    """New SWAP edges specify ``src_currency`` / ``dst_currency`` / ``rail_kind`` directly."""
    data = {
        "routes": [
            {
                "source": "binance",
                "dest": "binance",
                "src_currency": "USDT",
                "dst_currency": "USDC",
                "rail_kind": "swap",
                "network": "internal",
                "deposit_address": "binance-self-USDC",
                "fee_pct": "0.0005",
                "withdrawal_limit": "1000",
                "latency_p95_s": 5.0,
            }
        ]
    }
    routes = load_rail_routes(data)
    r = routes.route("binance", "binance", "USDT", dst_currency="USDC", rail_kind=RailKind.SWAP)
    assert r is not None
    assert r.rail_kind is RailKind.SWAP
    assert r.src_currency == "USDT"
    assert r.dst_currency == "USDC"


def test_config_loader_raises_when_neither_src_nor_legacy_currency_present() -> None:
    """Operator error: provided ``dst_currency`` but neither ``src_currency`` nor legacy ``currency``."""
    import pytest

    data = {
        "routes": [
            {
                "source": "binance",
                "dest": "binance",
                "dst_currency": "USDC",  # only dst, no src or legacy currency
                "network": "internal",
                "deposit_address": "x",
                "fee_pct": "0",
                "withdrawal_limit": "100",
                "latency_p95_s": 5.0,
            }
        ]
    }
    with pytest.raises(KeyError, match="src_currency"):
        load_rail_routes(data)


def test_config_loader_swap_edge_without_dst_currency_defaults_to_src() -> None:
    """If operator provides ``src_currency`` without explicit ``dst_currency``, the loader treats it as
    a same-currency edge - common operator shorthand for a withdraw-type edge.
    """
    data = {
        "routes": [
            {
                "source": "binance",
                "dest": "self",
                "src_currency": "USDT",
                "network": "arbitrum",
                "deposit_address": "self-addr",
                "fee_pct": "0.001",
                "withdrawal_limit": "1000",
                "latency_p95_s": 60.0,
            }
        ]
    }
    routes = load_rail_routes(data)
    r = routes.route("binance", "self", "USDT")
    assert r is not None and r.dst_currency == "USDT"
