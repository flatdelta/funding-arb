"""A top-up must be cheaper than the entry it serves."""

from __future__ import annotations

from decimal import Decimal

from bot.application.services.funding_economics import (
    DEFAULT_LANE_COST_USD,
    DEFAULT_LANE_COSTS_USD,
    lane_cost_usd,
    top_up_is_uneconomic,
)


def test_unknown_venue_pays_a_hub_hop() -> None:
    assert lane_cost_usd("bingx", DEFAULT_LANE_COSTS_USD) == DEFAULT_LANE_COST_USD
    assert lane_cost_usd("aster", DEFAULT_LANE_COSTS_USD) == Decimal("0.30")


def test_small_candidate_does_not_carry_a_trc20_hop() -> None:
    uneconomic, cost = top_up_is_uneconomic(ev_net_usd=Decimal("1.20"), venues=["kucoin"], costs={})
    assert uneconomic
    assert cost == Decimal("1.50")


def test_large_candidate_does() -> None:
    uneconomic, _ = top_up_is_uneconomic(ev_net_usd=Decimal("4.00"), venues=["kucoin"], costs={})
    assert not uneconomic


def test_both_legs_starved_pay_both_lanes() -> None:
    uneconomic, cost = top_up_is_uneconomic(
        ev_net_usd=Decimal("1.70"), venues=["kucoin", "aster"], costs=DEFAULT_LANE_COSTS_USD
    )
    assert cost == Decimal("1.80")
    assert uneconomic


def test_negative_expected_net_never_justifies_a_transfer() -> None:
    uneconomic, _ = top_up_is_uneconomic(ev_net_usd=Decimal("-0.50"), venues=["aster"], costs={"aster": Decimal(0)})
    assert uneconomic
