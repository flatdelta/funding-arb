"""RebalancePolicy - the treasury's economic decision logic."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from treasury.domain.capital import CapitalSnapshot, VenueCapital


# #
# Inputs
@dataclass(frozen=True, slots=True)
class FundingRequest:
    dest_venue: str
    currency: str
    amount: Decimal
    ref: str = ""


class RailKind(StrEnum):
    """* ``WITHDRAW`` - moves funds OUT of a venue to a different venue's
      deposit address (or to ``self``). Src/dst currency are equal.
    * ``SWAP`` - converts currency WITHIN the same venue (CEX-internal
      Convert API or spot trade). Src and dst venue are equal; src and
      dst currency differ.
    """

    WITHDRAW = "withdraw"
    SWAP = "swap"


@dataclass(frozen=True, slots=True)
class RailQuote:
    """Single edge in the rail graph."""

    source: str
    dest: str
    fee_pct: Decimal
    latency_s: float
    available: bool = True
    # Currency awareness. Defaults preserve pre-B.1 behaviour
    # (currency-agnostic single-hop).
    src_currency: str = ""
    dst_currency: str = ""
    rail_kind: RailKind = RailKind.WITHDRAW
    # Flat cost of crossing this edge, in src_currency units.
    fee_flat: Decimal = Decimal(0)
    # Per-transfer ceiling the venue (or our own risk limit) enforces. The
    # executor rejects an over-limit command outright, so a planner that
    # doesn't know the ceiling can only produce chains that die on dispatch.
    max_amount: Decimal | None = None
    # Smallest amount the source venue accepts on this edge.
    min_amount: Decimal = Decimal(0)
    amount_step: Decimal = Decimal(0)


class RailTable:
    """Lookup of per-edge rail quotes. Immutable in use (policy never mutates)."""

    def __init__(self, quotes: Iterable[RailQuote]) -> None:
        self._quotes_full: dict[tuple[str, str, str, str, RailKind], RailQuote] = {}
        # Secondary index by (source, dest) -> first-inserted; preserves
        # pre-B.1 lookup semantics for legacy callers (policy.evaluate_
        # rebalance and policy.plan_funding) which don't carry currency.
        self._quotes_by_pair: dict[tuple[str, str], RailQuote] = {}
        for q in quotes:
            self._quotes_full[(q.source, q.dest, q.src_currency, q.dst_currency, q.rail_kind)] = q
            self._quotes_by_pair.setdefault((q.source, q.dest), q)

    def quote(
        self,
        source: str,
        dest: str,
        src_currency: str | None = None,
        dst_currency: str | None = None,
        rail_kind: RailKind = RailKind.WITHDRAW,
    ) -> RailQuote | None:
        """Return the matching quote."""
        if src_currency is None:
            return self._quotes_by_pair.get((source, dest))
        dst = dst_currency if dst_currency is not None else src_currency
        return self._quotes_full.get((source, dest, src_currency, dst, rail_kind))

    def all_edges(self) -> Iterable[RailQuote]:
        """Iterate every distinct edge. Used by the multi-hop pathfinder to build the graph."""
        return self._quotes_full.values()

    def edges_from(self, source: str, currency: str) -> list[RailQuote]:
        """Return all edges leaving ``(source, currency)`` - used by Dijkstra/BFS pathfinder to
        enumerate neighbours.
        """
        return [q for q in self._quotes_full.values() if q.source == source and q.src_currency == currency]


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    counterparty_cap_pct: Decimal
    rebalance_min_pct: Decimal
    rebalance_min_abs: Decimal
    per_venue_cap_pct: Mapping[str, Decimal] = field(default_factory=dict)


# #
# Outputs
@dataclass(frozen=True, slots=True)
class FundingLeg:
    """One leg of a funding plan."""

    source_venue: str
    amount: Decimal
    # Currency at the source (for the OUTBOUND first hop). For single-hop legs
    # this equals the request's currency; for cross- mesh legs it's the
    # SOURCE-side currency (e.g. USDT) which the first SWAP hop will convert
    # toward the dest currency.
    source_currency: str = ""
    # Multi-hop chain (empty = legacy single-hop).
    path: tuple[RailQuote, ...] = ()


@dataclass(frozen=True, slots=True)
class FundingPlan:
    legs: tuple[FundingLeg, ...]


# Floor for a multi-hop same-currency leg - see the dust guard in plan_funding.
# One currency unit is below every venue minimum we route through, so anything
# smaller is unroutable by construction.
_MIN_MULTI_HOP_LEG = Decimal("1")

# See _tail_is_immaterial - a shortfall may not exceed this share of the ask.
_TOLERABLE_SHORTFALL_FRACTION = Decimal("0.01")


def size_leg(
    *,
    wanted: Decimal,
    reservable: Decimal,
    path: tuple[RailQuote, ...],
) -> Decimal:
    """Largest amount this path can actually carry, or zero."""
    if not path:
        return min(wanted, reservable) if reservable > 0 else Decimal(0)
    flat_total = sum((e.fee_flat for e in path), Decimal(0))
    # Send enough that `wanted` ARRIVES: without the gross-up a single source
    # could never satisfy a request, because the fee would always leave the
    # delivered amount short and the planner would go looking for a source that
    # doesn't exist.
    take = min(wanted + flat_total, reservable - path[0].fee_flat)
    ceiling = min((e.max_amount for e in path if e.max_amount is not None), default=None)
    if ceiling is not None:
        take = min(take, ceiling)
    # A destination that only accepts whole units (lighter) makes any finer
    # plan a plan the rail will round anyway. Size on what will actually be
    # carried so the ledger and the wire agree - the executor quantises too, as
    # the last defence, because a successor hop is re-sized after planning to
    # whatever its predecessor delivered.
    take = _floor_to_first_step(take, path)
    if take <= 0 or not clears_hop_minimums(take, path):
        return Decimal(0)
    return take


def _floor_to_first_step(amount: Decimal, path: tuple[RailQuote, ...]) -> Decimal:
    """Round down to the granularity of the first edge that declares one."""
    for edge in path:
        if edge.amount_step > 0:
            return (amount // edge.amount_step) * edge.amount_step
    return amount


def clears_hop_minimums(gross: Decimal, path: tuple[RailQuote, ...]) -> bool:
    """Does ``gross`` still clear every hop's floor as fees eat into it?"""
    carried = gross
    for edge in path:
        if edge.min_amount > 0 and carried < edge.min_amount:
            return False
        carried -= edge.fee_flat
    return True


def delivered_amount(gross: Decimal, path: tuple[RailQuote, ...]) -> Decimal:
    """What reaches the destination after every hop's flat fee."""
    return gross - sum((e.fee_flat for e in path), Decimal(0))


@dataclass(frozen=True, slots=True)
class FundingRejected:
    reason: str


@dataclass(frozen=True, slots=True)
class RebalanceTransfer:
    """One leg of a rebalance plan."""

    source_venue: str
    dest_venue: str
    amount: Decimal
    currency: str = "USDC"  # default preserves pre-B.3 behaviour


@dataclass(frozen=True, slots=True)
class RebalanceDecision:
    transfers: tuple[RebalanceTransfer, ...]

    @property
    def is_no_action(self) -> bool:
        return not self.transfers


@dataclass(slots=True)
class _Bucket:
    """Mutable working amount during surplus/deficit matching."""

    venue: str
    amt: Decimal


# #
# Policy
class RebalancePolicy:
    def __init__(self, config: PolicyConfig) -> None:
        self._config = config

    def _cap_limit(self, snapshot: CapitalSnapshot, venue: str) -> Decimal:
        pct = self._config.per_venue_cap_pct.get(venue, self._config.counterparty_cap_pct)
        return snapshot.total_capital * pct

    def plan_funding(
        self, snapshot: CapitalSnapshot, request: FundingRequest, rails: RailTable
    ) -> FundingPlan | FundingRejected:
        # 1. Counterparty cap on the destination - refuse to over-concentrate,
        #    regardless of how much idle capital exists elsewhere. Cap is
        #    per-currency: only the dest's own currency holdings count.
        dest_v = snapshot.venue(request.dest_venue, request.currency)
        dest_total = dest_v.total if dest_v is not None else Decimal(0)
        if dest_total + request.amount > self._cap_limit(snapshot, request.dest_venue):
            return FundingRejected("counterparty_cap")

        # 2. Candidate sources: same currency as request, not the dest,
        #    not degraded, with a usable rail.
        priced: list[tuple[Decimal, float, str, Decimal]] = []
        for v in snapshot.venues:
            if v.currency != request.currency:
                continue
            if v.venue == request.dest_venue or v.degraded or v.reservable <= 0:
                continue
            quote = rails.quote(v.venue, request.dest_venue, src_currency=request.currency)
            if quote is None or not quote.available:
                continue
            priced.append((quote.fee_pct, quote.latency_s, v.venue, v.reservable))

        # 3. Cheapest fee, then lowest latency. Drain each in turn.
        priced.sort(key=lambda item: (item[0], item[1]))
        legs: list[FundingLeg] = []
        remaining = request.amount
        for _fee, _lat, venue, reservable in priced:
            if remaining <= 0:
                break
            quote = rails.quote(venue, request.dest_venue, src_currency=request.currency)
            edge: tuple[RailQuote, ...] = (quote,) if quote is not None else ()
            take = size_leg(wanted=remaining, reservable=reservable, path=edge)
            if take <= 0:
                continue  # lane can't carry anything for this source
            legs.append(FundingLeg(source_venue=venue, amount=take, source_currency=request.currency))
            remaining -= delivered_amount(take, edge)

        # 3b. Same-currency sources reachable only via a MULTI-HOP path (e.g.
        # lighter USDC -> self -> binance USDC: no direct edge exists, and the
        # cross-mesh pass below skips same-currency venues).
        if remaining > 0:
            from treasury.domain.pathfinder import find_cheapest_path

            direct_sources = {venue for _f, _l, venue, _r in priced}
            same_currency_paths: list[tuple[Decimal, str, Decimal, tuple[RailQuote, ...]]] = []
            for v in snapshot.venues:
                if v.currency != request.currency:
                    continue
                if v.venue == request.dest_venue or v.degraded or v.reservable <= 0:
                    continue
                if v.venue in direct_sources:
                    continue  # already drained above
                if v.reservable < _MIN_MULTI_HOP_LEG:
                    # Dust: every hop of a chain carries its own venue / bridge
                    # minimum (lighter fast 4 USDC, HL bridge 5), so a sub-unit
                    # leg can only ever produce a stuck chain. Leave it idle
                    # rather than reserve it.
                    continue
                path = find_cheapest_path(
                    source_venue=v.venue,
                    source_currency=request.currency,
                    dest_venue=request.dest_venue,
                    dest_currency=request.currency,
                    table=rails,
                )
                if not path:
                    continue
                path_cost = sum(
                    (e.fee_pct + Decimal(str(e.latency_s)) * Decimal("0.0001") for e in path),
                    Decimal(0),
                )
                same_currency_paths.append((path_cost, v.venue, v.reservable, tuple(path)))
            same_currency_paths.sort(key=lambda item: item[0])
            for _cost, venue, reservable, edge_chain in same_currency_paths:
                if remaining <= 0:
                    break
                take = size_leg(wanted=remaining, reservable=reservable, path=edge_chain)
                if take < _MIN_MULTI_HOP_LEG:
                    continue
                legs.append(
                    FundingLeg(
                        source_venue=venue,
                        amount=take,
                        source_currency=request.currency,
                        path=edge_chain,
                    )
                )
                remaining -= delivered_amount(take, edge_chain)

        # 5b: cross-mesh fallback. If same-currency sources didn't cover the
        # full request, reach into other currencies (e.g. USDT pools) and let
        # the pathfinder build a multi-hop path (swap + withdraw + bridge) to
        # the dest.
        if remaining > 0:
            # Local import - pathfinder imports RailQuote/RailTable from this
            # module, so a top-level import would close a cycle.
            from treasury.domain.pathfinder import find_cheapest_path

            cross_mesh_candidates: list[tuple[Decimal, str, str, Decimal, tuple[RailQuote, ...]]] = []
            for v in snapshot.venues:
                if v.currency == request.currency:
                    continue  # already considered above
                if v.venue == request.dest_venue or v.degraded or v.reservable <= 0:
                    continue
                path = find_cheapest_path(
                    source_venue=v.venue,
                    source_currency=v.currency,
                    dest_venue=request.dest_venue,
                    dest_currency=request.currency,
                    table=rails,
                )
                if not path:
                    continue
                # Total path cost = sum of edge fee_pct + latency-weighted.
                path_cost = sum(
                    (e.fee_pct + Decimal(str(e.latency_s)) * Decimal("0.0001") for e in path),
                    Decimal(0),
                )
                cross_mesh_candidates.append((path_cost, v.venue, v.currency, v.reservable, tuple(path)))
            # Rank by cheapest total path cost.
            cross_mesh_candidates.sort(key=lambda item: item[0])
            for _cost, venue, src_cur, reservable, edge_chain in cross_mesh_candidates:
                if remaining <= 0:
                    break
                # Through `size_leg`, like both passes above. Sizing a
                # cross-currency leg by hand was the one place the planner
                # still sent the NOMINAL: no gross-up, so the chain's flat fees
                # came out of the ask and the venue landed short; no lane
                # ceiling, so a leg could exceed a withdrawal_limit the
                # executor would refuse as `over_limit`; no hop minimums, so a
                # chain could be planned that its last hop rejects.
                take = size_leg(wanted=remaining, reservable=reservable, path=edge_chain)
                if take < _MIN_MULTI_HOP_LEG:
                    continue  # same per-hop-minimum floor as the pass above
                legs.append(
                    FundingLeg(
                        source_venue=venue,
                        amount=take,
                        source_currency=src_cur,
                        path=edge_chain,
                    )
                )
                # What the next source still has to cover is what this one
                # DELIVERS, not what it sends.
                remaining -= delivered_amount(take, edge_chain)

        # A shortfall smaller than the per-hop floor is unroutable BY THIS
        # POLICY'S OWN DEFINITION - both passes above skip a leg that small
        # because no venue minimum would accept it. Failing the whole plan over
        # such a tail throws away legs that are ready to move, and it does so
        # permanently: a chain that delivers pays rail cost, so the residue it
        # leaves is always the previous nominal MINUS the fee, and the next
        # request at the same nominal can never be satisfied by it.
        if remaining > 0 and not _tail_is_immaterial(remaining, request.amount, legs):
            return FundingRejected("insufficient_reservable")
        return FundingPlan(legs=tuple(legs))

    def evaluate_rebalance(self, snapshot: CapitalSnapshot, rails: RailTable) -> RebalanceDecision:
        """Plan transfers to even out venue balances within each currency."""
        active = [v for v in snapshot.venues if not v.degraded]
        if not active:  # pragma: no cover - snapshots always carry venues
            return RebalanceDecision(())

        # Group active venues by currency. Each currency mesh is evaluated
        # independently - same gates, same matching.
        by_currency: dict[str, list[VenueCapital]] = {}
        for v in active:
            by_currency.setdefault(v.currency, []).append(v)

        all_transfers: list[RebalanceTransfer] = []
        for currency, venues_in_currency in by_currency.items():
            mesh_total = sum((v.total for v in venues_in_currency), Decimal(0))
            if mesh_total <= 0:
                continue
            target = mesh_total / len(venues_in_currency)
            surpluses = sorted(
                (_Bucket(v.venue, v.total - target) for v in venues_in_currency if v.total - target > 0),
                key=lambda b: b.amt,
                reverse=True,
            )
            if not surpluses:
                continue

            # Trigger gates apply per-currency: a USDT imbalance can fire even
            # if the USDC mesh is balanced (and vice versa).
            largest = surpluses[0].amt
            if largest < self._config.rebalance_min_abs:
                continue
            if largest / mesh_total < self._config.rebalance_min_pct:
                continue

            deficits = sorted(
                (_Bucket(v.venue, target - v.total) for v in venues_in_currency if target - v.total > 0),
                key=lambda b: b.amt,
                reverse=True,
            )
            i = j = 0
            while i < len(surpluses) and j < len(deficits):
                surplus, deficit = surpluses[i], deficits[j]
                move = surplus.amt if surplus.amt < deficit.amt else deficit.amt
                quote = rails.quote(surplus.venue, deficit.venue, src_currency=currency)
                if quote is not None and quote.available:
                    all_transfers.append(
                        RebalanceTransfer(
                            source_venue=surplus.venue,
                            dest_venue=deficit.venue,
                            amount=move,
                            currency=currency,
                        )
                    )
                surplus.amt -= move
                deficit.amt -= move
                if surplus.amt <= 0:
                    i += 1
                if deficit.amt <= 0:
                    j += 1
        return RebalanceDecision(tuple(all_transfers))


def _tail_is_immaterial(remaining: Decimal, asked: Decimal, legs: list[FundingLeg]) -> bool:
    """May a plan ship while still short by ``remaining``?"""
    if not legs:
        return False
    return remaining < _MIN_MULTI_HOP_LEG and remaining <= asked * _TOLERABLE_SHORTFALL_FRACTION
