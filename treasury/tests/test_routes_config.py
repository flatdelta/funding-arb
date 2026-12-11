"""TDD spec for the rail routes config loader."""

from __future__ import annotations

from decimal import Decimal

import pytest

from treasury.infrastructure.rail.routes_config import load_rail_routes, route_whitelist


def _data() -> dict:
    return {
        "routes": [
            {
                "source": "binance",
                "dest": "okx",
                "currency": "USDC",
                "network": "arbitrum",
                "deposit_address": "0xOKX",
                "fee_pct": "0.0005",
                "withdrawal_limit": "20",
                "latency_p95_s": 600,
            },
            {
                "source": "okx",
                "dest": "binance",
                "currency": "USDC",
                "network": "arbitrum",
                "deposit_address": "0xBINANCE",
                "fee_pct": "0.001",
                "withdrawal_limit": "20",
                "latency_p95_s": 900,
            },
        ]
    }


def test_loads_routes_and_resolves_edge() -> None:
    routes = load_rail_routes(_data())
    r = routes.route("binance", "okx", "USDC")
    assert r is not None
    assert r.deposit_address == "0xOKX"
    assert r.network == "arbitrum"
    assert r.fee_pct == Decimal("0.0005")
    assert r.withdrawal_limit == Decimal("20")
    assert r.latency_p95_s == 600.0


def test_whitelist_is_the_set_of_route_addresses() -> None:
    assert route_whitelist(load_rail_routes(_data())) == frozenset({"0xOKX", "0xBINANCE"})


def test_unavailable_defaults_true_overridable() -> None:
    data = {"routes": [{**_data()["routes"][0], "available": False}]}
    routes = load_rail_routes(data)
    assert routes.route("binance", "okx", "USDC").available is False


def test_missing_required_field_raises() -> None:
    bad = {"routes": [{"source": "binance", "dest": "okx", "currency": "USDC"}]}  # no address/network/...
    with pytest.raises(KeyError):
        load_rail_routes(bad)


def test_empty_routes() -> None:
    routes = load_rail_routes({"routes": []})
    assert route_whitelist(routes) == frozenset()
    assert routes.route("binance", "okx", "USDC") is None


class TestMinimumIsAFloor:
    @staticmethod
    def _one_route(min_amount: str | None) -> dict:
        route = {
            "source": "phemex",
            "dest": "binance",
            "currency": "USDT",
            "network": "TRC20",
            "deposit_address": "T-addr",
            "fee_pct": "0",
            "fee_flat": "1.0",
            "withdrawal_limit": "500",
            "latency_p95_s": 180,
        }
        if min_amount is not None:
            route["min_amount"] = min_amount
        return {"routes": [route]}

    @staticmethod
    def _overlay(min_amount: str) -> dict:
        return {"lanes": {"phemex>binance>USDT>TRC20": {"min_amount": min_amount}}}

    def test_the_operators_higher_floor_survives_a_lower_measurement(self) -> None:
        routes = load_rail_routes(self._one_route("11.0"), self._overlay("5.0"))

        assert routes.route("phemex", "binance", "USDT").min_amount == Decimal("11.0")

    def test_a_higher_measurement_raises_the_floor(self) -> None:
        routes = load_rail_routes(self._one_route("3.0"), self._overlay("5.0"))

        assert routes.route("phemex", "binance", "USDT").min_amount == Decimal("5.0")

    def test_a_measurement_alone_still_applies(self) -> None:
        routes = load_rail_routes(self._one_route(None), self._overlay("5.0"))

        assert routes.route("phemex", "binance", "USDT").min_amount == Decimal("5.0")

    def test_no_measurement_keeps_the_config(self) -> None:
        routes = load_rail_routes(self._one_route("11.0"), None)

        assert routes.route("phemex", "binance", "USDT").min_amount == Decimal("11.0")
