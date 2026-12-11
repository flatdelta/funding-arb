"""Tests for currency-aware policy."""

from __future__ import annotations

from decimal import Decimal

from treasury.domain.capital import CapitalSnapshot, VenueCapital
from treasury.domain.policy import (
    FundingRequest,
    PolicyConfig,
    RailQuote,
    RailTable,
    RebalancePolicy,
    RebalanceTransfer,
)


def _snap(*venues: VenueCapital) -> CapitalSnapshot:
    total = sum((v.total for v in venues), Decimal(0))
    return CapitalSnapshot(total_capital=total, venues=tuple(venues))


def _v(venue: str, total: str, currency: str = "USDC") -> VenueCapital:
    return VenueCapital(venue=venue, total=Decimal(total), currency=currency)


def _q(source: str, dest: str, currency: str = "USDC", *, fee: str = "0.001") -> RailQuote:
    return RailQuote(
        source=source,
        dest=dest,
        fee_pct=Decimal(fee),
        latency_s=60.0,
        src_currency=currency,
        dst_currency=currency,
    )


def _policy() -> RebalancePolicy:
    return RebalancePolicy(
        PolicyConfig(
            counterparty_cap_pct=Decimal("0.40"),
            rebalance_min_pct=Decimal("0.05"),
            rebalance_min_abs=Decimal("50"),
        )
    )


# evaluate_rebalance per-currency grouping


def test_rebalance_isolates_currency_meshes() -> None:
    """USDT mesh and USDC mesh evaluate independently."""
    snap = _snap(
        _v("aster", "700", "USDT"),
        _v("binance", "300", "USDT"),
        # USDC mesh is balanced - should produce no moves
        _v("binance_c", "500", "USDC"),
        _v("hyperliquid", "500", "USDC"),
    )
    rails = RailTable(
        [
            _q("aster", "binance", "USDT"),
            _q("binance", "aster", "USDT"),
            _q("binance_c", "hyperliquid", "USDC"),
            _q("hyperliquid", "binance_c", "USDC"),
        ]
    )
    decision = _policy().evaluate_rebalance(snap, rails)
    assert all(t.currency == "USDT" for t in decision.transfers)
    # Exactly one USDT move: aster -> binance, amount=200 (target=500 each)
    assert decision.transfers == (
        RebalanceTransfer(source_venue="aster", dest_venue="binance", amount=Decimal("200"), currency="USDT"),
    )


def test_rebalance_emits_transfers_in_both_currencies_when_both_unbalanced() -> None:
    """Both meshes can need rebalancing simultaneously - the policy emits transfers tagged per
    currency.
    """
    snap = _snap(
        _v("aster", "700", "USDT"),
        _v("binance", "300", "USDT"),
        _v("binance_c", "700", "USDC"),
        _v("hyperliquid", "300", "USDC"),
    )
    rails = RailTable(
        [
            _q("aster", "binance", "USDT"),
            _q("binance_c", "hyperliquid", "USDC"),
        ]
    )
    decision = _policy().evaluate_rebalance(snap, rails)
    currencies_moved = {t.currency for t in decision.transfers}
    assert currencies_moved == {"USDT", "USDC"}


def test_rebalance_uses_per_currency_rail_lookup() -> None:
    """The policy must use src_currency in the rail lookup."""
    snap = _snap(
        _v("aster", "700", "USDT"),
        _v("binance", "300", "USDT"),
    )
    # No USDT route - only an irrelevant USDC route
    rails = RailTable([_q("aster", "binance", "USDC")])
    decision = _policy().evaluate_rebalance(snap, rails)
    assert decision.transfers == ()


def test_rebalance_below_per_mesh_threshold_no_action() -> None:
    """Threshold gates apply per mesh."""
    snap = _snap(
        _v("aster", "30", "USDT"),
        _v("binance", "20", "USDT"),  # imbalance 5 - under abs gate (50)
        _v("hyperliquid", "5000", "USDC"),  # big USDC stash inflates total
    )
    rails = RailTable([_q("aster", "binance", "USDT")])
    decision = _policy().evaluate_rebalance(snap, rails)
    assert decision.transfers == ()


def test_rebalance_skips_empty_currency_mesh() -> None:
    """A mesh with all-zero balances doesn't trigger or crash on the target = mesh_total / N division."""
    snap = _snap(
        _v("aster", "0", "USDT"),
        _v("binance", "0", "USDT"),
        _v("hyperliquid", "500", "USDC"),
        _v("binance_c", "500", "USDC"),
    )
    rails = RailTable([_q("aster", "binance", "USDT")])
    decision = _policy().evaluate_rebalance(snap, rails)
    assert decision.transfers == ()


# plan_funding per-currency


def test_plan_funding_only_considers_same_currency_sources() -> None:
    """Funding a USDT request from a venue holding only USDC is invalid (no currency match)."""
    snap = _snap(
        _v("aster", "100", "USDT"),
        _v("binance", "0", "USDT"),  # destination, currently empty
        _v("hyperliquid", "500", "USDC"),  # plenty of USDC, but wrong currency
    )
    rails = RailTable(
        [
            _q("aster", "binance", "USDT"),
            _q("hyperliquid", "binance", "USDC"),  # exists but wrong currency
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDT", amount=Decimal("100"))
    plan = _policy().plan_funding(snap, req, rails)
    # plan should pull from aster (USDT-matching), not hyperliquid
    from treasury.domain.policy import FundingPlan

    assert isinstance(plan, FundingPlan)
    sources = {leg.source_venue for leg in plan.legs}
    assert sources == {"aster"}


def test_plan_funding_uses_currency_in_counterparty_cap() -> None:
    """Counterparty cap looks at dest's holdings IN THE SAME CURRENCY as the request."""
    snap = _snap(
        _v("binance", "400", "USDC"),  # already at 40% cap if total is 1000 across one mesh
        _v("binance", "0", "USDT"),
        _v("aster", "100", "USDT"),
        _v("hyperliquid", "500", "USDC"),
    )
    rails = RailTable([_q("aster", "binance", "USDT")])
    req = FundingRequest(dest_venue="binance", currency="USDT", amount=Decimal("100"))
    plan = _policy().plan_funding(snap, req, rails)
    from treasury.domain.policy import FundingPlan

    assert isinstance(plan, FundingPlan)


def test_rebalance_transfer_carries_currency() -> None:
    """Pin the dataclass field: B.5 coordinator dispatch reads .currency."""
    t = RebalanceTransfer(source_venue="binance", dest_venue="aster", amount=Decimal("100"), currency="USDT")
    assert t.currency == "USDT"


# plan_funding cross-mesh fallback (B.5b.2)


def test_plan_funding_falls_back_to_cross_mesh_when_same_currency_short() -> None:
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("hyperliquid", "11", "USDC"),  # dest, currently underfunded
        _v("binance", "0.002", "USDC"),  # near-zero same-currency
        _v("binance", "1000", "USDT"),  # plenty cross-currency
    )
    rails = RailTable(
        [
            _q("binance", "binance", currency="USDT", fee="0.0005"),  # placeholder; replaced below
        ]
    )
    # Build the full graph: binance USDT->USDC swap + binance USDC->self +
    # self->HL
    rails = RailTable(
        [
            RailQuote(
                "binance",
                "binance",
                Decimal("0.0005"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote("binance", "self", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "hyperliquid", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("300"))
    plan = _policy().plan_funding(snap, req, rails)
    assert isinstance(plan, FundingPlan)
    # binance(USDC) reservable was 0.002 (effectively zero), so the plan
    # consists of one cross-mesh leg from binance(USDT).
    assert len(plan.legs) == 1
    leg = plan.legs[0]
    assert leg.source_venue == "binance"
    assert leg.source_currency == "USDT"
    assert leg.amount == Decimal("300")
    assert len(leg.path) == 3  # swap + withdraw + bridge
    assert leg.path[0].rail_kind == RailKind.SWAP
    assert leg.path[0].src_currency == "USDT"
    assert leg.path[0].dst_currency == "USDC"


def test_plan_funding_prefers_same_currency_then_cross_mesh() -> None:
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("hyperliquid", "11", "USDC"),
        _v("binance", "50", "USDC"),
        _v("binance", "1000", "USDT"),  # cross-mesh backup
    )
    rails = RailTable(
        [
            # USDC direct
            _q("binance", "hyperliquid", currency="USDC"),
            # USDT cross-mesh chain
            RailQuote(
                "binance",
                "binance",
                Decimal("0.0005"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote("binance", "self", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "hyperliquid", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("300"))
    plan = _policy().plan_funding(snap, req, rails)
    assert isinstance(plan, FundingPlan)
    assert plan.legs[0].source_currency == "USDC"
    assert plan.legs[0].amount == Decimal("50")
    assert plan.legs[0].path == ()
    assert plan.legs[1].source_currency == "USDT"
    assert plan.legs[1].amount == Decimal("250")
    # Path: SWAP on binance + direct binance->hyperliquid (the fixture also has
    # the direct USDC route, so pathfinder uses it instead of the longer
    # binance->self->hyperliquid chain). 2 hops total.
    assert len(plan.legs[1].path) == 2


def test_plan_funding_rejects_when_no_path_in_any_currency() -> None:
    """Dest is fully isolated in the rail graph -> reject."""
    snap = _snap(_v("hyperliquid", "0", "USDC"), _v("binance", "1000", "USDT"))
    rails = RailTable([_q("binance", "okx", currency="USDT")])  # unrelated route
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("300"))
    plan = _policy().plan_funding(snap, req, rails)
    from treasury.domain.policy import FundingRejected as Rej

    assert isinstance(plan, Rej)


def test_plan_funding_cross_mesh_skips_degraded_and_dest_sources() -> None:
    """Cross-mesh candidate loop must skip the same exclusions as the same-currency loop: dest itself,
    degraded venues, zero reservable.
    """
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        # Both candidates have USDT but should be skipped.
        VenueCapital(venue="degraded_cex", total=Decimal("500"), currency="USDT", degraded=True),
        VenueCapital(venue="hyperliquid", total=Decimal("100"), currency="USDT"),  # self
        # Real candidate
        _v("binance", "500", "USDT"),
    )
    rails = RailTable(
        [
            RailQuote(
                "binance",
                "binance",
                Decimal("0.0005"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote("binance", "hyperliquid", Decimal("0.0001"), 60.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("100"))
    plan = _policy().plan_funding(snap, req, rails)
    assert isinstance(plan, FundingPlan)
    (leg,) = plan.legs
    assert leg.source_venue == "binance"  # not degraded_cex or hyperliquid-self


def test_plan_funding_cross_mesh_stops_when_request_satisfied() -> None:
    """Greedy fill exits the cross-mesh loop once the deficit is covered, even if more cross-currency
    sources are available.
    """
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        _v("binance", "1000", "USDT"),  # plenty
        _v("okx", "1000", "USDT"),  # alternative - should not be touched
    )
    rails = RailTable(
        [
            RailQuote(
                "binance",
                "binance",
                Decimal("0.0001"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote(
                "binance",
                "hyperliquid",
                Decimal("0.0001"),
                60.0,
                src_currency="USDC",
                dst_currency="USDC",
            ),
            # okx alternative - more expensive so binance picked first
            RailQuote(
                "okx",
                "okx",
                Decimal("0.001"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote(
                "okx",
                "hyperliquid",
                Decimal("0.001"),
                120.0,
                src_currency="USDC",
                dst_currency="USDC",
            ),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("100"))
    plan = _policy().plan_funding(snap, req, rails)
    assert isinstance(plan, FundingPlan)
    (leg,) = plan.legs  # exactly one leg - okx not touched
    assert leg.source_venue == "binance"


def test_plan_funding_legacy_single_hop_unaffected() -> None:
    """Pre-B.5b behaviour preserved: when same-currency sources are sufficient, no cross-mesh fallback
    fires.
    """
    from treasury.domain.policy import FundingPlan

    snap = _snap(_v("aster", "100", "USDT"), _v("binance", "500", "USDT"))
    rails = RailTable([_q("binance", "aster", currency="USDT")])
    req = FundingRequest(dest_venue="aster", currency="USDT", amount=Decimal("100"))
    plan = _policy().plan_funding(snap, req, rails)
    assert isinstance(plan, FundingPlan)
    (leg,) = plan.legs
    assert leg.path == ()
    assert leg.source_currency == "USDT"


def test_plan_funding_uses_same_currency_source_reachable_only_by_path() -> None:
    """lighter holds USDC but has no direct edge to binance - the money is reachable only as lighter ->
    self -> binance.
    """
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("binance", "0", "USDC"),  # dest, empty
        _v("lighter", "50", "USDC"),  # same currency, multi-hop only
    )
    rails = RailTable(
        [
            RailQuote("lighter", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("5"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert len(plan.legs) == 1
    leg = plan.legs[0]
    assert leg.source_venue == "lighter"
    assert leg.source_currency == "USDC"
    assert leg.amount == Decimal("5")
    # The multi-hop chain rides on the leg so the coordinator reserves every
    # hop up front.
    assert [(e.source, e.dest) for e in leg.path] == [("lighter", "self"), ("self", "binance")]
    assert all(e.rail_kind is not RailKind.SWAP for e in leg.path)


def test_plan_funding_skips_dust_on_multi_hop_paths() -> None:
    """Sub-unit reservables can't clear per-hop venue minimums (lighter fast 4 USDC, HL bridge 5) -
    reserving them only creates stuck chains.
    """
    from treasury.domain.policy import FundingRejected

    snap = _snap(
        _v("binance", "0", "USDC"),
        _v("lighter", "0.004", "USDC"),  # dust
        _v("okx", "500", "USDT"),  # unrelated liquidity so the cap isn't the blocker
    )
    rails = RailTable(
        [
            RailQuote("lighter", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("5"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingRejected)
    assert plan.reason == "insufficient_reservable"


def test_multi_hop_leg_skips_sub_minimum_remainder() -> None:
    from treasury.domain.policy import FundingRejected

    snap = _snap(
        _v("binance", "0", "USDC"),
        _v("bybit", "4.93", "USDC"),  # direct route, drained first
        _v("lighter", "50", "USDC"),  # multi-hop, would take the 0.07 tail
    )
    rails = RailTable(
        [
            RailQuote("bybit", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("lighter", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("5"))

    plan = _policy().plan_funding(snap, req, rails)

    # The 0.07 tail is dropped, so the request can't be covered in full -
    # funding is all-or-nothing, and a clean rejection beats dispatching a
    # chain whose first hop dies on the venue minimum and releases every
    # sibling leg with it (that is exactly what happened live).
    assert isinstance(plan, FundingRejected)
    assert plan.reason == "insufficient_reservable"


def test_multi_hop_leg_taken_when_remainder_clears_the_floor() -> None:
    from treasury.domain.policy import FundingPlan

    snap = _snap(
        _v("binance", "0", "USDC"),
        _v("bybit", "4.93", "USDC"),
        _v("lighter", "50", "USDC"),
    )
    rails = RailTable(
        [
            RailQuote("bybit", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("lighter", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("9"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert [leg.source_venue for leg in plan.legs] == ["bybit", "lighter"]
    assert plan.legs[1].amount == Decimal("4.07")


def test_multi_hop_pass_skips_unreachable_and_dust_sources() -> None:
    from treasury.domain.policy import FundingPlan

    snap = _snap(
        _v("binance", "0", "USDC"),
        _v("kucoin", "500", "USDC"),  # no rail out of kucoin at all
        _v("phemex", "0.5", "USDC"),  # reachable but dust
        _v("lighter", "50", "USDC"),  # the real source
    )
    rails = RailTable(
        [
            RailQuote("lighter", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("phemex", "self", Decimal("0.0001"), 180.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("6"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert [leg.source_venue for leg in plan.legs] == ["lighter"]


def test_cross_mesh_tail_below_floor_is_dropped() -> None:
    """The per-hop floor applies to cross-CURRENCY legs too - a swap+ withdraw chain for pennies dies
    on the same venue minimums.
    """
    from treasury.domain.policy import FundingRejected, RailKind

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        _v("binance", "0.4", "USDT"),  # dust in the other mesh
    )
    rails = RailTable(
        [
            RailQuote(
                "binance",
                "binance",
                Decimal("0.0005"),
                5.0,
                src_currency="USDT",
                dst_currency="USDC",
                rail_kind=RailKind.SWAP,
            ),
            RailQuote("binance", "self", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "hyperliquid", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("5"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingRejected)


def test_multi_hop_passes_stop_once_request_is_covered() -> None:
    """Both path-based passes must break as soon as the request is filled - otherwise every remaining
    venue would be drained into surplus legs.
    """
    from treasury.domain.policy import FundingPlan, RailKind

    snap = _snap(
        _v("binance", "0", "USDC"),
        _v("lighter", "50", "USDC"),  # covers the request alone (multi-hop)
        _v("kucoin", "50", "USDC"),  # second same-currency multi-hop source
        _v("okx", "500", "USDT"),  # cross-mesh source, must stay untouched
    )
    rails = RailTable(
        [
            RailQuote("lighter", "self", Decimal("0.0001"), 100.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("kucoin", "self", Decimal("0.0002"), 300.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote(
                "okx", "okx", Decimal("0.0005"), 5.0, src_currency="USDT", dst_currency="USDC", rail_kind=RailKind.SWAP
            ),
            RailQuote("okx", "binance", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="binance", currency="USDC", amount=Decimal("10"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    # cheapest path wins, request covered, no surplus legs from kucoin/okx
    assert [(leg.source_venue, leg.amount) for leg in plan.legs] == [("lighter", Decimal("10"))]


def test_cross_mesh_drops_dust_tail_but_keeps_the_viable_leg() -> None:
    """Cross-currency pass: a viable leg is taken, a sub-minimum tail from a second source is dropped
    (it would die on the venue minimum).
    """
    from treasury.domain.policy import FundingRejected, RailKind

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        _v("binance", "6", "USDT"),  # viable
        _v("bybit", "0.4", "USDT"),  # dust tail
        _v("okx", "500", "USDT"),  # headroom so the counterparty cap isn't the blocker
    )

    def swap(venue: str) -> RailQuote:
        return RailQuote(
            venue, venue, Decimal("0.0005"), 5.0, src_currency="USDT", dst_currency="USDC", rail_kind=RailKind.SWAP
        )

    rails = RailTable(
        [
            swap("binance"),
            swap("bybit"),
            RailQuote("binance", "self", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("bybit", "self", Decimal("0.0002"), 120.0, src_currency="USDC", dst_currency="USDC"),
            RailQuote("self", "hyperliquid", Decimal("0.0001"), 120.0, src_currency="USDC", dst_currency="USDC"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("6.4"))

    plan = _policy().plan_funding(snap, req, rails)

    # binance covers 6 of 6.4 and the 0.4 bybit tail is below the per-hop
    # floor, so it is skipped rather than dispatched as a doomed hop. okx sits
    # behind it in the cost ranking but its own leg would also be a 0.4 tail -
    # nothing can complete the request, and funding is all-or-nothing, so the
    # planner rejects cleanly.
    assert isinstance(plan, FundingRejected)
    assert plan.reason == "insufficient_reservable"


# cross-mesh legs are sized like every other leg
# The cross-CURRENCY pass sized its leg by hand - `min(reservable, remaining)`,
# then `remaining -= take` - while both passes above ran `size_leg` and
# subtracted `delivered_amount`.


def _swap(venue: str, *, src: str = "USDT", dst: str = "USDC") -> RailQuote:
    from treasury.domain.policy import RailKind

    return RailQuote(
        venue,
        venue,
        Decimal(0),
        5.0,
        src_currency=src,
        dst_currency=dst,
        rail_kind=RailKind.SWAP,
    )


def _withdraw(
    source: str,
    dest: str,
    *,
    currency: str = "USDC",
    flat: str = "0",
    max_amount: str | None = None,
    min_amount: str = "0",
) -> RailQuote:
    return RailQuote(
        source,
        dest,
        Decimal(0),
        120.0,
        src_currency=currency,
        dst_currency=currency,
        fee_flat=Decimal(flat),
        max_amount=Decimal(max_amount) if max_amount is not None else None,
        min_amount=Decimal(min_amount),
    )


def test_cross_mesh_leg_is_grossed_up_so_the_ask_arrives() -> None:
    """300 asked, 1.70 of flat fees on the chain -> send 301.70."""
    from treasury.domain.policy import FundingPlan, delivered_amount

    snap = _snap(_v("hyperliquid", "0", "USDC"), _v("binance", "1000", "USDT"))
    rails = RailTable(
        [
            _swap("binance"),
            _withdraw("binance", "self", flat="1.5"),
            _withdraw("self", "hyperliquid", flat="0.2"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("300"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert len(plan.legs) == 1
    assert plan.legs[0].amount == Decimal("301.7")
    assert delivered_amount(plan.legs[0].amount, plan.legs[0].path) == Decimal("300")


def test_the_next_cross_mesh_source_covers_what_the_first_actually_delivers() -> None:
    """The bug, in one assertion: a capped first leg left the remainder short by the fees it paid, and
    the planner called the request covered.
    """
    from treasury.domain.policy import FundingPlan, delivered_amount

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        _v("binance", "100", "USDT"),  # cheapest, but cannot cover the ask
        _v("okx", "1000", "USDT"),
    )
    rails = RailTable(
        [
            _swap("binance"),
            _withdraw("binance", "hyperliquid", flat="1.5"),
            _swap("okx"),
            _withdraw("okx", "hyperliquid", flat="1.5"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("300"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert len(plan.legs) == 2
    delivered = sum(delivered_amount(leg.amount, leg.path) for leg in plan.legs)
    assert delivered == Decimal("300")  # was 297.00: each leg's fee went missing


def test_a_cross_mesh_leg_respects_the_lanes_ceiling() -> None:
    """`withdrawal_limit` is 500 on our lanes and the executor refuses an over-limit command outright,
    leaving the chain for the reaper.
    """
    from treasury.domain.policy import FundingPlan

    snap = _snap(
        _v("hyperliquid", "0", "USDC"),
        _v("binance", "1000", "USDT"),
        _v("okx", "1000", "USDT"),
    )
    rails = RailTable(
        [
            _swap("binance"),
            _withdraw("binance", "hyperliquid", flat="1.5", max_amount="500"),
            _swap("okx"),
            _withdraw("okx", "hyperliquid", flat="1.5", max_amount="500"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("800"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingPlan)
    assert [leg.amount for leg in plan.legs] == [Decimal("500"), Decimal("303")]
    assert all(leg.amount <= Decimal("500") for leg in plan.legs)


def test_a_cross_mesh_chain_its_last_hop_would_refuse_is_not_planned() -> None:
    """The amount shrinks along a chain, so it is the last hop that fails first."""
    from treasury.domain.policy import FundingRejected

    snap = _snap(_v("hyperliquid", "0", "USDC"), _v("binance", "1000", "USDT"))
    rails = RailTable(
        [
            _swap("binance"),
            _withdraw("binance", "self", flat="1.5"),
            _withdraw("self", "hyperliquid", flat="0", min_amount="50"),
        ]
    )
    req = FundingRequest(dest_venue="hyperliquid", currency="USDC", amount=Decimal("20"))

    plan = _policy().plan_funding(snap, req, rails)

    assert isinstance(plan, FundingRejected)
    assert plan.reason == "insufficient_reservable"
