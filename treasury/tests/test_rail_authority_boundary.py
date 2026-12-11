"""The routes config grants permission; the overlay only measures."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from treasury.domain.policy import size_leg
from treasury.infrastructure.rail.routes_config import lane_key, load_rail_routes, route_whitelist


_CONFIG = {
    "routes": [
        {
            "source": "binance",
            "dest": "mexc",
            "currency": "USDT",
            "network": "TRC20",
            "deposit_address": "T-legit",
            "fee_pct": "0",
            "fee_flat": "1.3",
            "declared_fee": "1.3",
            "withdrawal_limit": "60",
            "min_amount": "5",
            "latency_p95_s": 60.0,
        }
    ]
}


def _loaded(overlay: dict | None = None):
    return load_rail_routes(json.loads(json.dumps(_CONFIG)), overlay)


def test_overlay_cannot_introduce_a_destination() -> None:
    # The attack this forbids: a compromised or buggy coordinator adding an
    # address it may then withdraw to once the executor restarts.
    hostile = {
        "lanes": {
            lane_key("binance", "mexc", "USDT", "TRC20"): {
                "fee_flat": "1.5",
                "deposit_address": "T-attacker",
                "dest": "attacker",
            }
        }
    }

    routes = _loaded(hostile)

    assert route_whitelist(routes) == frozenset({"T-legit"})
    assert routes.route("binance", "mexc", "USDT").deposit_address == "T-legit"


def test_overlay_cannot_raise_our_risk_ceiling() -> None:
    # The ceiling is a risk decision an operator makes; venue maxima are
    # millions and would not constrain anything.
    routes = _loaded({"lanes": {lane_key("binance", "mexc", "USDT", "TRC20"): {"withdrawal_limit": "999999"}}})

    assert routes.route("binance", "mexc", "USDT").withdrawal_limit == Decimal("60")


def test_overlay_cannot_steer_the_declared_fee() -> None:
    # declared_fee is forwarded to the venue at withdraw; fee_flat is a
    # measurement.
    routes = _loaded({"lanes": {lane_key("binance", "mexc", "USDT", "TRC20"): {"fee_flat": "7.7"}}})
    route = routes.route("binance", "mexc", "USDT")

    assert route.fee_flat == Decimal("7.7")
    assert route.declared_fee == Decimal("1.3")


def test_overlay_supplies_what_it_is_for() -> None:
    routes = _loaded({"lanes": {lane_key("binance", "mexc", "USDT", "TRC20"): {"fee_flat": "1.5", "min_amount": "9"}}})
    quote = routes.cost_table().quote("binance", "mexc", src_currency="USDT")

    assert quote.fee_flat == Decimal("1.5")
    assert quote.min_amount == Decimal("9")


def test_missing_overlay_falls_back_to_the_config() -> None:
    # A refresh that has never run, or a venue that reports nothing (gate,
    # phemex), must leave the rail usable.
    quote = _loaded(None).cost_table().quote("binance", "mexc", src_currency="USDT")

    assert quote.fee_flat == Decimal("1.3")
    assert quote.min_amount == Decimal("5")


def test_unparseable_overlay_value_falls_back_instead_of_zeroing() -> None:
    routes = _loaded({"lanes": {lane_key("binance", "mexc", "USDT", "TRC20"): {"fee_flat": "n/a"}}})

    assert routes.route("binance", "mexc", "USDT").fee_flat == Decimal("1.3")


def test_planner_never_sizes_a_leg_the_executor_would_reject() -> None:
    """The executor rejects `amount > withdrawal_limit` with over_limit and the chain then waits for
    the reaper.
    """
    routes = _loaded()
    table = routes.cost_table()
    for route in routes.all():
        quote = table.quote(route.source, route.dest, src_currency=route.src_currency)
        # Ask for far more than the lane can carry: the planner must clamp to
        # something the executor's own check would accept.
        sized = size_leg(wanted=Decimal("10000"), reservable=Decimal("10000"), path=(quote,))
        assert sized <= route.withdrawal_limit, f"{route.source}->{route.dest} plans above its own ceiling"


def test_parity_holds_against_the_live_routes_file() -> None:
    # The fixture above is synthetic; this runs the same invariant over the
    # real configuration so a hand edit cannot break it silently.
    raw = json.loads(Path("config_treasury_routes.json").read_text())
    routes = load_rail_routes(raw)
    table = routes.cost_table()
    offenders = []
    for route in routes.all():
        quote = table.quote(
            route.source,
            route.dest,
            src_currency=route.src_currency,
            dst_currency=route.dst_currency,
            rail_kind=route.rail_kind,
        )
        if quote is None:
            continue
        sized = size_leg(wanted=Decimal("1000000"), reservable=Decimal("1000000"), path=(quote,))
        if sized > route.withdrawal_limit:
            offenders.append(
                f"{route.source}->{route.dest} {route.src_currency}: sized {sized} > limit {route.withdrawal_limit}"
            )
    assert not offenders, offenders
