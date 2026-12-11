"""Load rail routes from operator config (deposit addresses, networks, limits)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from treasury.domain.policy import RailKind
from treasury.infrastructure.rail.routes import RailRoute, RailRoutes


def _route_from_dict(r: dict) -> RailRoute:
    """Build a RailRoute from one JSON dict."""
    if "src_currency" in r or "dst_currency" in r:
        raw_src: str | None = r.get("src_currency") or r.get("currency")
        if raw_src is None:
            raise KeyError("src_currency")
        src: str = raw_src
        dst: str = r.get("dst_currency") or src
    else:
        src = r["currency"]  # legacy single-currency entry
        dst = src
    kind_raw = r.get("rail_kind", RailKind.WITHDRAW.value)
    rail_kind = kind_raw if isinstance(kind_raw, RailKind) else RailKind(kind_raw)

    return RailRoute(
        source=r["source"],
        dest=r["dest"],
        src_currency=src,
        dst_currency=dst,
        network=r["network"],
        deposit_address=r["deposit_address"],
        fee_pct=Decimal(str(r["fee_pct"])),
        withdrawal_limit=Decimal(str(r["withdrawal_limit"])),
        latency_p95_s=float(r["latency_p95_s"]),
        available=bool(r.get("available", True)),
        fee_flat=Decimal(str(r.get("fee_flat", 0))),
        declared_fee=Decimal(str(r.get("declared_fee", r.get("fee_flat", 0)))),
        min_amount=Decimal(str(r.get("min_amount", 0))),
        amount_step=Decimal(str(r.get("amount_step", 0))),
        params={str(k): str(v) for k, v in (r.get("params") or {}).items()},
        rail_kind=rail_kind,
    )


def lane_key(source: str, dest: str, currency: str, network: str) -> str:
    """Overlay key for one lane. Deliberately not the deposit address - the overlay must not be able to
    name a destination (see below).
    """
    return f"{source}>{dest}>{currency}>{network}"


def load_rail_routes(data: dict, overlay: dict | None = None) -> RailRoutes:
    """Build the route table from the operator's config, optionally with venue-measured numbers layered
    on top.
    """
    # Operator-friendly: skip dicts without a `source` key so the routes array
    # can host stand-alone comment entries (e.g. a lane header that documents
    # the next group of routes). Real routes still raise KeyError on a missing
    # required field - that's the fail-loud guarantee for misconfigured live
    # entries.
    lanes = (overlay or {}).get("lanes", {})
    routes = []
    for raw in data.get("routes", []):
        if "source" not in raw:
            continue
        route = _route_from_dict(raw)
        measured = lanes.get(lane_key(raw["source"], raw["dest"], raw.get("currency", ""), raw.get("network", "")))
        if measured:
            # Replace by FIELD, never by merging dicts: a merged dict would let
            # the overlay's fee_flat flow into declared_fee through its
            # fallback and silently steer a live dispatch parameter. Two named
            # fields is the whole permitted surface.
            route = replace(
                route,
                fee_flat=_decimal_or(measured.get("fee_flat"), route.fee_flat),
                min_amount=max(
                    _decimal_or(measured.get("min_amount"), route.min_amount),
                    route.min_amount,
                ),
            )
        routes.append(route)
    return RailRoutes(routes)


def _decimal_or(value: object, fallback: Decimal) -> Decimal:
    """Overlay value when present and parseable, else the config's."""
    if value is None:
        return fallback
    try:
        return Decimal(str(value))
    except ArithmeticError, TypeError, ValueError:
        return fallback


def route_whitelist(routes: RailRoutes) -> frozenset[str]:
    return frozenset(r.deposit_address for r in routes.all())
