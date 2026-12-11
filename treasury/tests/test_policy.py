"""TDD spec for RebalancePolicy - pure, no I/O."""

from __future__ import annotations

from decimal import Decimal

from treasury.domain.capital import CapitalSnapshot, VenueCapital
from treasury.domain.policy import (
    FundingRejected,
    FundingRequest,
    PolicyConfig,
    RailQuote,
    RailTable,
    RebalancePolicy,
)


def _snapshot(total: str, venues: list[VenueCapital]) -> CapitalSnapshot:
    return CapitalSnapshot(total_capital=Decimal(total), venues=tuple(venues))


def _v(venue: str, total: str, *, in_margin: str = "0", buffer: str = "0", degraded: bool = False) -> VenueCapital:
    return VenueCapital(
        venue=venue,
        total=Decimal(total),
        in_margin=Decimal(in_margin),
        protected_buffer=Decimal(buffer),
        degraded=degraded,
    )


def _rails(*quotes: RailQuote) -> RailTable:
    return RailTable(quotes)


def _q(
    source: str,
    dest: str,
    *,
    fee_pct: str = "0.001",
    latency_s: float = 60.0,
    available: bool = True,
    currency: str = "USDC",
    fee_flat: str = "0",
    max_amount: str | None = None,
    min_amount: str = "0",
    amount_step: str = "0",
) -> RailQuote:
    # ``currency`` defaults to USDC to match the VenueCapital fixture's default
    # in this test module (post-B.3 the policy is currency-aware and requires
    # matching src/dst on quote lookups).
    return RailQuote(
        source=source,
        dest=dest,
        fee_pct=Decimal(fee_pct),
        latency_s=latency_s,
        available=available,
        src_currency=currency,
        dst_currency=currency,
        fee_flat=Decimal(fee_flat),
        max_amount=Decimal(max_amount) if max_amount is not None else None,
        min_amount=Decimal(min_amount),
        amount_step=Decimal(amount_step),
    )


def _policy(**over: object) -> RebalancePolicy:
    cfg = PolicyConfig(
        counterparty_cap_pct=Decimal("0.40"),
        rebalance_min_pct=Decimal("0.05"),
        rebalance_min_abs=Decimal("50"),
        per_venue_cap_pct=over.get("per_venue_cap_pct", {}),  # type: ignore[arg-type]
    )
    return RebalancePolicy(cfg)


# #
# plan_funding
def test_plan_funding_picks_cheapest_source() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300"), _v("bybit", "300")])
    req = FundingRequest(dest_venue="aster", currency="USDC", amount=Decimal("100"))
    rails = _rails(
        _q("lighter", "aster", fee_pct="0.002"),
        _q("bybit", "aster", fee_pct="0.001"),  # cheaper
    )
    plan = _policy().plan_funding(snap, req, rails)
    assert not isinstance(plan, FundingRejected)
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [("bybit", Decimal("100"))]


def test_plan_funding_splits_across_sources_cheapest_first() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "200"), _v("bybit", "200")])
    req = FundingRequest(dest_venue="aster", currency="USDC", amount=Decimal("300"))
    rails = _rails(
        _q("bybit", "aster", fee_pct="0.001"),  # cheapest - drain fully first
        _q("lighter", "aster", fee_pct="0.002"),
    )
    plan = _policy().plan_funding(snap, req, rails)
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [
        ("bybit", Decimal("200")),
        ("lighter", Decimal("100")),
    ]


def test_protected_buffer_excluded_from_reservable() -> None:
    # lighter holds 300 but 120 is protected buffer -> only 180 lendable
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300", buffer="120")])
    rails = _rails(_q("lighter", "aster"))
    pol = _policy()

    ok = pol.plan_funding(snap, FundingRequest("aster", "USDC", Decimal("180")), rails)
    assert [(leg.source_venue, leg.amount) for leg in ok.legs] == [("lighter", Decimal("180"))]

    too_much = pol.plan_funding(snap, FundingRequest("aster", "USDC", Decimal("181")), rails)
    assert isinstance(too_much, FundingRejected)
    assert too_much.reason == "insufficient_reservable"


def test_in_margin_excluded_from_reservable() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300", in_margin="250")])
    rails = _rails(_q("lighter", "aster"))
    plan = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("50")), rails)
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [("lighter", Decimal("50"))]


def test_counterparty_cap_blocks_destination() -> None:
    # cap 40% of 1000 = 400; aster already at 350 -> can only take 50
    snap = _snapshot("1000", [_v("aster", "350"), _v("lighter", "500")])
    rails = _rails(_q("lighter", "aster"))
    rejected = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("100")), rails)
    assert isinstance(rejected, FundingRejected)
    assert rejected.reason == "counterparty_cap"


def test_within_cap_is_funded() -> None:
    snap = _snapshot("1000", [_v("aster", "350"), _v("lighter", "500")])
    rails = _rails(_q("lighter", "aster"))
    plan = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("40")), rails)
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [("lighter", Decimal("40"))]


def test_caps_win_over_idle_capital() -> None:
    # huge idle on lighter, but aster is already at its cap -> refuse anyway
    snap = _snapshot("1000", [_v("aster", "400"), _v("lighter", "600")])
    rails = _rails(_q("lighter", "aster"))
    rejected = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("10")), rails)
    assert isinstance(rejected, FundingRejected)
    assert rejected.reason == "counterparty_cap"


def test_per_venue_cap_override_tighter() -> None:
    # lighter (DEX) gets a tighter 10% cap as destination
    snap = _snapshot("1000", [_v("lighter", "80"), _v("aster", "500")])
    rails = _rails(_q("aster", "lighter"))
    pol = _policy(per_venue_cap_pct={"lighter": Decimal("0.10")})  # 100 cap
    rejected = pol.plan_funding(snap, FundingRequest("lighter", "USDC", Decimal("50")), rails)
    assert isinstance(rejected, FundingRejected)
    assert rejected.reason == "counterparty_cap"


def test_degraded_venue_excluded_as_source() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300", degraded=True), _v("bybit", "300")])
    rails = _rails(_q("lighter", "aster", fee_pct="0.0001"), _q("bybit", "aster", fee_pct="0.002"))
    plan = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("100")), rails)
    # lighter is cheaper but degraded -> must source from bybit
    assert [leg.source_venue for leg in plan.legs] == ["bybit"]


def test_unavailable_rail_source_skipped() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300"), _v("bybit", "300")])
    rails = _rails(_q("lighter", "aster", available=False), _q("bybit", "aster"))
    plan = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("100")), rails)
    assert [leg.source_venue for leg in plan.legs] == ["bybit"]


def test_no_legal_source_returns_rejected() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "50")])
    rails = _rails(_q("lighter", "aster"))
    rejected = _policy().plan_funding(snap, FundingRequest("aster", "USDC", Decimal("200")), rails)
    assert isinstance(rejected, FundingRejected)
    assert rejected.reason == "insufficient_reservable"


def test_plan_funding_is_referentially_transparent() -> None:
    snap = _snapshot("1000", [_v("aster", "100"), _v("lighter", "300")])
    req = FundingRequest("aster", "USDC", Decimal("100"))
    rails = _rails(_q("lighter", "aster"))
    pol = _policy()
    first = pol.plan_funding(snap, req, rails)
    second = pol.plan_funding(snap, req, rails)
    assert first == second


# #
# evaluate_rebalance
def test_rebalance_zero_imbalance_no_action() -> None:
    snap = _snapshot("1000", [_v("aster", "500"), _v("lighter", "500")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter")))
    assert decision.is_no_action


def test_rebalance_below_pct_no_action() -> None:
    # surplus 20 = 2% < 5% min_pct (and 20 < 50 abs) -> no action
    snap = _snapshot("1000", [_v("aster", "520"), _v("lighter", "480")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter")))
    assert decision.is_no_action


def test_rebalance_above_pct_but_below_abs_no_action() -> None:
    # total 100: surplus 8 = 8% >= 5% pct, but 8 < 50 abs -> both required, no action
    snap = _snapshot("100", [_v("aster", "58"), _v("lighter", "42")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter")))
    assert decision.is_no_action


def test_rebalance_above_both_thresholds_proposes_transfer() -> None:
    # target 500 each; aster +200 (20%, >=50) -> move 200 aster->lighter
    snap = _snapshot("1000", [_v("aster", "700"), _v("lighter", "300")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter")))
    assert not decision.is_no_action
    assert [(t.source_venue, t.dest_venue, t.amount) for t in decision.transfers] == [
        ("aster", "lighter", Decimal("200"))
    ]


def test_rebalance_above_abs_but_below_pct_no_action() -> None:
    # total 10000: surplus 60 >= 50 abs, but 60/10000 = 0.6% < 5% pct -> no action
    snap = _snapshot("10000", [_v("aster", "5060"), _v("lighter", "4940")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter")))
    assert decision.is_no_action


def test_rebalance_skips_pair_when_rail_unavailable() -> None:
    # imbalance crosses thresholds, but there is no usable rail to move it
    snap = _snapshot("1000", [_v("aster", "700"), _v("lighter", "300")])
    decision = _policy().evaluate_rebalance(snap, _rails(_q("aster", "lighter", available=False)))
    assert decision.is_no_action  # wanted to act, but no rail -> nothing emitted


def test_rebalance_splits_one_surplus_across_two_deficits() -> None:
    # aster +300; bybit -150, lighter -150 (total 1500, target 500)
    snap = _snapshot("1500", [_v("aster", "800"), _v("bybit", "350"), _v("lighter", "350")])
    rails = _rails(_q("aster", "bybit"), _q("aster", "lighter"))
    decision = _policy().evaluate_rebalance(snap, rails)
    moved = sorted((t.dest_venue, t.amount) for t in decision.transfers)
    assert all(t.source_venue == "aster" for t in decision.transfers)
    assert moved == [("bybit", Decimal("150")), ("lighter", Decimal("150"))]


def test_rebalance_two_surpluses_fill_one_deficit() -> None:
    # A +100, B +50, C -150 (total 600, target 200): C's deficit outlasts A
    snap = _snapshot("600", [_v("aster", "300"), _v("bybit", "250"), _v("okx", "50")])
    rails = _rails(_q("aster", "okx"), _q("bybit", "okx"))
    decision = _policy().evaluate_rebalance(snap, rails)
    moved = [(t.source_venue, t.dest_venue, t.amount) for t in decision.transfers]
    assert moved == [("aster", "okx", Decimal("100")), ("bybit", "okx", Decimal("50"))]


# rail constraints the planner must respect


class TestPlannerRespectsRailLimits:
    def test_leg_fits_under_the_lanes_ceiling(self) -> None:
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "1000"), _v("mexc", "0")])
        rails = _rails(_q("binance", "mexc", max_amount="60"))

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("50"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        assert [leg.amount for leg in plan.legs] == [Decimal("50")]

    def test_request_above_the_ceiling_is_refused_up_front(self) -> None:
        # The executor rejects an over-limit command outright, so a planner
        # blind to the ceiling can only produce a chain that strands until the
        # reaper.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "1000"), _v("mexc", "0")])
        rails = _rails(_q("binance", "mexc", max_amount="60"))

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("300"), currency="USDC"),
            rails,
        )

        assert isinstance(plan, FundingRejected)

    def test_leg_is_grossed_up_so_the_requested_amount_arrives(self) -> None:
        # The flat fee comes out of the amount, so sending exactly what was
        # asked delivers less than was asked.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "500"), _v("mexc", "0")])
        rails = _rails(_q("binance", "mexc", fee_flat="1.5"))

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("100"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        assert [leg.amount for leg in plan.legs] == [Decimal("101.5")]

    def test_source_keeps_room_for_a_fee_charged_on_top(self) -> None:
        # Draining to the last dollar is what produced "not enough asset
        # balance" live: some venues take the flat fee on top of the amount,
        # and we don't model which ones.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "100"), _v("mexc", "0")])
        rails = _rails(_q("binance", "mexc", fee_flat="1.5"))

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("200"), currency="USDC"),
            rails,
        )

        # Can't cover 200, but the attempt must stop at 98.5 rather than ask
        # the venue for the full 100 it appears to hold.
        assert isinstance(plan, FundingRejected)

    def test_multi_hop_is_capped_by_its_narrowest_hop(self) -> None:
        policy = _policy()
        snapshot = _snapshot("1000", [_v("lighter", "500"), _v("binance", "0")])
        rails = _rails(
            _q("lighter", "self_l1", max_amount="400"),
            _q("self_l1", "binance", max_amount="60"),
        )

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="binance", amount=Decimal("55"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        assert [leg.amount for leg in plan.legs] == [Decimal("55")]

    def test_multi_hop_grosses_up_for_every_hops_fee(self) -> None:
        policy = _policy()
        snapshot = _snapshot("1000", [_v("lighter", "500"), _v("binance", "0")])
        rails = _rails(
            _q("lighter", "self_l1", fee_flat="1"),
            _q("self_l1", "binance", fee_flat="0.5"),
        )

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="binance", amount=Decimal("50"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        assert [leg.amount for leg in plan.legs] == [Decimal("51.5")]

    def test_second_source_covers_what_the_first_could_not_deliver(self) -> None:
        # binance can only send 49 of its 50 (fee headroom), delivering 48 -
        # the shortfall has to come from somewhere, not be declared satisfied.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "50"), _v("okx", "500"), _v("mexc", "0")])
        rails = _rails(
            _q("binance", "mexc", fee_pct="0.001", fee_flat="1"),
            _q("okx", "mexc", fee_pct="0.002", fee_flat="1"),
        )

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("100"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        sent = [leg.amount for leg in plan.legs]
        assert sent[0] == Decimal("49")
        # okx covers the 52 still owed (100 - 48 delivered) plus its fee
        assert sent[1] == Decimal("53")

    def test_source_that_cannot_even_cover_the_fee_is_skipped(self) -> None:
        # A balance below the lane's flat fee is unroutable.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("binance", "0.5"), _v("okx", "500"), _v("mexc", "0")])
        rails = _rails(
            _q("binance", "mexc", fee_pct="0.001", fee_flat="1.5"),
            _q("okx", "mexc", fee_pct="0.002", fee_flat="1"),
        )

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="mexc", amount=Decimal("100"), currency="USDC"),
            rails,
        )

        assert not isinstance(plan, FundingRejected)
        # Only okx funds it; the dust source contributes nothing.
        assert [leg.source_venue for leg in plan.legs] == ["okx"]
        assert plan.legs[0].amount == Decimal("101")

    def test_leg_below_a_hops_venue_minimum_is_not_planned(self) -> None:
        # Venue floors run 0.1 to 10 across our lanes; a 5 USDT leg out of
        # bitget (min 10) is planned and then rejected at dispatch.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("bitget", "500"), _v("binance", "0")])
        rails = _rails(_q("bitget", "binance", min_amount="10"))

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="binance", amount=Decimal("5"), currency="USDC"),
            rails,
        )

        assert isinstance(plan, FundingRejected)

    def test_minimum_is_checked_against_what_reaches_each_hop(self) -> None:
        # The amount SHRINKS along a chain, so the last hop fails first: 10
        # leaves lighter, 5 arrives at the wallet, and the onward lane wants 6.
        policy = _policy()
        snapshot = _snapshot("1000", [_v("lighter", "500"), _v("binance", "0")])
        rails = _rails(
            _q("lighter", "self_l1", fee_flat="5", min_amount="1"),
            _q("self_l1", "binance", min_amount="6"),
        )

        plan = policy.plan_funding(
            snapshot,
            FundingRequest(dest_venue="binance", amount=Decimal("5"), currency="USDC"),
            rails,
        )

        assert isinstance(plan, FundingRejected)


# #
# #
def test_a_shortfall_below_the_hop_floor_still_delivers() -> None:
    """A chain that delivers pays rail cost, so what it leaves behind is always the previous nominal
    MINUS the fee - and the next request at the same nominal can never be covered by it.
    """
    snap = _snapshot("1000", [_v("lighter", "0"), _v("self", "364.43")])
    req = FundingRequest(dest_venue="lighter", currency="USDC", amount=Decimal("365"))
    rails = _rails(_q("self", "lighter", fee_pct="0"))

    plan = _policy().plan_funding(snap, req, rails)

    assert not isinstance(plan, FundingRejected)
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [("self", Decimal("364.43"))]


def test_a_routable_shortfall_is_still_a_rejection() -> None:
    """One unit is the floor for a reason - above it the money is movable, and silently
    under-delivering would hide a real shortage.
    """
    snap = _snapshot("1000", [_v("lighter", "0"), _v("self", "300")])
    req = FundingRequest(dest_venue="lighter", currency="USDC", amount=Decimal("365"))
    rails = _rails(_q("self", "lighter", fee_pct="0"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingRejected)
    assert plan.reason == "insufficient_reservable"


def test_nothing_sourceable_is_still_a_rejection() -> None:
    """The tolerance must not turn an empty plan into a success."""
    snap = _snapshot("1000", [_v("lighter", "0"), _v("self", "0.4")])
    req = FundingRequest(dest_venue="lighter", currency="USDC", amount=Decimal("0.9"))
    rails = _rails(_q("self", "lighter", fee_pct="0"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingRejected)


# #
# #
def test_a_leg_is_sized_to_what_the_destination_can_accept() -> None:
    """lighter's deposit intent refuses anything with a fractional part, so planning 364.43 plans a
    transfer the rail must round anyway.
    """
    snap = _snapshot("1000", [_v("lighter", "0"), _v("self", "500")])
    req = FundingRequest(dest_venue="lighter", currency="USDC", amount=Decimal("364.43464"))
    rails = _rails(_q("self", "lighter", fee_pct="0", amount_step="1"))

    plan = _policy().plan_funding(snap, req, rails)

    assert not isinstance(plan, FundingRejected)
    assert plan.legs[0].amount == Decimal("364")


def test_a_lane_without_a_step_keeps_its_exact_amount() -> None:
    snap = _snapshot("1000", [_v("aster", "0"), _v("self", "500")])
    req = FundingRequest(dest_venue="aster", currency="USDC", amount=Decimal("364.43464"))
    rails = _rails(_q("self", "aster", fee_pct="0"))

    plan = _policy().plan_funding(snap, req, rails)

    assert plan.legs[0].amount == Decimal("364.43464")
