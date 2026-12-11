"""Rail route table - the "physics" of moving money between venues."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from treasury.domain.policy import RailKind, RailQuote, RailTable


@dataclass(frozen=True, slots=True)
class RailRoute:
    source: str
    dest: str
    # Source-side currency at this edge. For WITHDRAW edges this is the
    # currency leaving the source venue (e.g. USDT off binance); for SWAP edges
    # it's the currency being converted from.
    src_currency: str
    # Destination-side currency. Equals src_currency for WITHDRAW edges;
    # differs for SWAP edges (USDT -> USDC same venue).
    dst_currency: str
    network: str
    deposit_address: str
    fee_pct: Decimal
    withdrawal_limit: Decimal
    latency_p95_s: float
    available: bool = True
    # What crossing this edge COSTS us, in src_currency units.
    fee_flat: Decimal = Decimal(0)
    # What we must DECLARE to the venue at withdraw (ccxt "fee" param). OKX
    # requires it and rejects the withdrawal without it.
    declared_fee: Decimal = Decimal(0)
    # Smallest transfer the SOURCE venue will accept on this lane.
    min_amount: Decimal = Decimal(0)
    # Granularity the DESTINATION accepts (see RailQuote.amount_step).
    # Operator-owned: it is a property of the receiving venue's deposit API,
    # not something the source exchange reports, so the limits refresher must
    # not overwrite it.
    amount_step: Decimal = Decimal(0)
    # Venue-specific ccxt params override (e.g. OKX needs {"chain":
    # "USDT-Arbitrum One"} because its chainName mapping is unreliable from the
    # generic ``network`` field). Operator-supplied values win.
    params: Mapping[str, str] = field(default_factory=dict)
    # Rail mechanism - WITHDRAW (default, src->dst venue) vs SWAP (same-venue
    # currency conversion via Convert API).
    rail_kind: RailKind = RailKind.WITHDRAW

    @property
    def currency(self) -> str:
        """Backwards-compat: pre-B.1 callers used ``.currency`` (single). Returns ``src_currency`` (==
        ``dst_currency`` for WITHDRAW edges, which is the only kind those callers were aware of).
        """
        return self.src_currency


class RailRoutes:
    def __init__(self, routes: Iterable[RailRoute]) -> None:
        self._routes = list(routes)
        # Indexed by full key. Legacy 3-tuple lookup (source, dest, currency)
        # is preserved via the ``route()`` shim below for callers that don't
        # carry rail_kind yet.
        self._by_edge: dict[tuple[str, str, str, str, RailKind], RailRoute] = {
            (r.source, r.dest, r.src_currency, r.dst_currency, r.rail_kind): r for r in self._routes
        }

    def route(
        self,
        source: str,
        dest: str,
        currency: str,
        *,
        dst_currency: str | None = None,
        rail_kind: RailKind = RailKind.WITHDRAW,
    ) -> RailRoute | None:
        """Look up a route. Pre-B.1 callers pass (source, dest, currency) and get the WITHDRAW edge for
        that currency.
        """
        dst_cur = dst_currency if dst_currency is not None else currency
        return self._by_edge.get((source, dest, currency, dst_cur, rail_kind))

    def all(self) -> list[RailRoute]:
        return list(self._routes)

    def cost_table(self) -> RailTable:
        return RailTable(
            RailQuote(
                source=r.source,
                dest=r.dest,
                fee_pct=r.fee_pct,
                latency_s=r.latency_p95_s,
                available=r.available,
                src_currency=r.src_currency,
                dst_currency=r.dst_currency,
                rail_kind=r.rail_kind,
                # Both were already on the route and simply not passed through,
                # which left the planner sizing legs the rail would refuse to
                # carry.
                fee_flat=r.fee_flat,
                max_amount=r.withdrawal_limit,
                min_amount=r.min_amount,
                amount_step=r.amount_step,
            )
            for r in self._routes
        )
