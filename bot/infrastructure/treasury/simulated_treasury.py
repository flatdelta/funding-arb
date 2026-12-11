"""SimulatedTreasury - dry_run asks for money and the money takes time."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import structlog

from bot.application.ports.clock import Clock
from bot.application.ports.funding_submitter import FundingRequest
from bot.application.ports.simulated_transfers import SimulatedTransfer, SimulatedTransferStore
from bot.application.services.simulated_venue_capital import SimulatedVenueCapital
from treasury.domain.capital import CapitalSnapshot, VenueCapital
from treasury.domain.policy import (
    FundingPlan,
    PolicyConfig,
    RailQuote,
    RailTable,
    RebalancePolicy,
)
from treasury.domain.policy import (
    FundingRequest as TreasuryFundingRequest,
)
from treasury.infrastructure.rail.routes_config import load_rail_routes


log = structlog.get_logger()


def _delivered_along(sent: Decimal, path: tuple[RailQuote, ...]) -> Decimal:
    """What arrives after every hop has taken its cut, hop by hop."""
    landing = sent
    for edge in path:
        landing = (landing - edge.fee_flat) * (Decimal(1) - edge.fee_pct)
    return landing


class SimulatedTreasury:
    def __init__(
        self,
        *,
        capital: SimulatedVenueCapital,
        transfers: SimulatedTransferStore,
        rails: RailTable,
        policy: RebalancePolicy,
        clock: Clock,
        protected_buffer: Decimal = Decimal(0),
        idle_buffer: Decimal | None = None,
        min_transfer_usd: Decimal = Decimal(0),
        currency_by_venue: dict[str, str] | None = None,
        default_currency: str = "USDT",
    ) -> None:
        self._capital = capital
        # Movements are rows: idempotency, the money in the air and every
        # landed top-up all survive a restart.
        self._transfers = transfers
        self._rails = rails
        self._policy = policy
        self._clock = clock
        self._protected_buffer = protected_buffer
        # A venue with no open leg keeps `idle_buffer` back instead of the full
        # buffer. None = the full buffer everywhere (old behaviour).
        self._idle_buffer = idle_buffer
        # The smallest top-up the bot ever asks for. When the whole system
        # cannot lend that much, every margin skip from here on is structural
        # and the operator should hear it once, not per ask.
        self._min_transfer_usd = min_transfer_usd
        self._pool_fundable: bool | None = None
        self._currency_by_venue = currency_by_venue or {}
        self._default_currency = default_currency
        # How many asks the planner refused outright -- the rest of the
        # reporting comes from the movement rows themselves.
        self.refused = 0
        self.planned = 0

    # FundingSubmitter

    async def submit(self, request: FundingRequest) -> None:
        now = self._clock.now()

        # Idempotency belongs to the REQUEST, and it is settled before the
        # plan: the bot re-submits the same key every tick while the venue
        # stays starved, and each of those ticks plans afresh against a
        # different snapshot. Deduping per leg row instead let a replayed key
        # ship whatever legs the new plan happened to add.
        if await self._transfers.has_movements(request.idempotency_key):
            return

        # The entry's own venues are not idle lenders, whatever they hold right
        # now.
        snapshot = await self._snapshot(at=now, entry_venues=frozenset(v.name for v in request.entry_venues))
        plan = self._policy.plan_funding(
            snapshot,
            TreasuryFundingRequest(
                dest_venue=request.dest_exchange.name, amount=request.amount, currency=request.currency
            ),
            self._rails,
        )
        if not isinstance(plan, FundingPlan) or not plan.legs:
            self.refused += 1
            reason = getattr(plan, "reason", "no_plan")
            log.info(
                "simulated_funding_refused", dest=request.dest_exchange.name, amount=str(request.amount), reason=reason
            )
            return

        for index, leg in enumerate(plan.legs):
            path = leg.path or tuple(
                q
                for q in [
                    self._rails.quote(leg.source_venue, request.dest_exchange.name, src_currency=request.currency)
                ]
                if q
            )
            lands = _delivered_along(leg.amount, path)
            latency = sum((e.latency_s for e in path), 0.0)
            # The money leaves now and arrives later: a venue that lent it
            # cannot also trade on it in the meantime, which is the whole
            # reason a transfer costs more than its fee.
            recorded = await self._transfers.record(
                SimulatedTransfer(
                    # One row per LEG. The live coordinator keys its legs the
                    # same way (``bot-fund:hyperliquid:2026081915:0``, ``:1``
                    # in the intent's own transfer_ids).
                    idempotency_key=f"{request.idempotency_key}:{index}",
                    source_venue=leg.source_venue,
                    dest_venue=request.dest_exchange.name,
                    currency=request.currency,
                    sent=leg.amount,
                    delivered=lands,
                    hops=len(path),
                    planned_at=now,
                    arrives_at=now + timedelta(seconds=latency),
                    symbol=request.ref or None,
                )
            )
            if not recorded:  # pragma: no cover - two processes on one key
                # `has_movements` already cleared this request, so a taken leg
                # key means another writer is mid-plan. Its legs, not ours:
                # stop rather than interleave two plans.
                log.warning(
                    "simulated_funding_leg_taken", dest=request.dest_exchange.name, key=request.idempotency_key
                )
                return
            self.planned += 1
            # The debit is visible on the next read, not on the next cache
            # expiry: a venue that just lent money cannot trade on it.
            self._capital.invalidate()
            log.info(
                "simulated_funding_planned",
                dest=request.dest_exchange.name,
                source=leg.source_venue,
                sent=f"{leg.amount:.2f}",
                lands=f"{lands:.2f}",
                hops=len(path),
                latency_s=int(latency),
            )

    # helpers

    def _currency(self, venue: str) -> str:
        return self._currency_by_venue.get(venue, self._default_currency)

    def _buffer_for(self, *, in_margin: Decimal) -> Decimal:
        """What this venue keeps back from the lender."""
        if in_margin > 0 or self._idle_buffer is None:
            return self._protected_buffer
        return self._idle_buffer

    def _entry_buffer_for(self, *, total: Decimal, in_margin: Decimal) -> Decimal:
        """What a venue of the entry being funded keeps back."""
        surplus = total - in_margin - self._protected_buffer
        if 0 < surplus < self._min_transfer_usd:
            return self._protected_buffer + surplus
        return self._protected_buffer

    def _report_pool(self, venues: list[VenueCapital]) -> None:
        """Say once, on each change of state, whether the system can still fund a single minimum
        top-up. `reservable` is the policy's own number (total - margin - buffer - reserved - in
        flight), summed over every venue; a pool under one transfer means the treasury is not slow
        or unlucky, it is arithmetically unable, and every `unsafe_margin` skip from then on is the
        buffer's doing.
        """
        if self._min_transfer_usd <= 0:
            return
        lendable = sum((v.reservable for v in venues), Decimal(0))
        fundable = lendable >= self._min_transfer_usd
        if fundable == self._pool_fundable:
            return
        self._pool_fundable = fundable
        lenders = sorted(v.venue for v in venues if v.reservable >= self._min_transfer_usd)
        locked = sum((v.protected_buffer for v in venues), Decimal(0))
        (log.info if fundable else log.warning)(
            "treasury_pool_fundable" if fundable else "treasury_pool_unfundable",
            lendable=f"{lendable:.2f}",
            min_transfer=f"{self._min_transfer_usd:.2f}",
            locked_in_buffers=f"{locked:.2f}",
            venues_able_to_send=lenders,
        )

    async def _snapshot(self, *, at: datetime, entry_venues: frozenset[str] = frozenset()) -> CapitalSnapshot:
        """The policy's view of our money, built from the simulated books."""
        venues = []
        pool = []
        total = Decimal(0)
        for name in self._capital.venues():
            balance = await self._capital.balance_by_name(name, at=at)
            total += balance.total_equity.amount
            in_margin = balance.used_margin.amount
            at_rest = VenueCapital(
                venue=name,
                total=balance.total_equity.amount,
                currency=self._currency(name),
                in_margin=in_margin,
                protected_buffer=self._buffer_for(in_margin=in_margin),
            )
            pool.append(at_rest)
            venues.append(
                replace(at_rest, protected_buffer=self._entry_buffer_for(total=at_rest.total, in_margin=in_margin))
                if name in entry_venues
                else at_rest
            )
        # The pool alert describes the SYSTEM, not this ask: reported on the
        # books at rest, or it would flip with every request that names a
        # different pair of venues.
        self._report_pool(pool)
        # Every venue, in every currency - the policy does its own filtering
        # and it does it TWICE, on purpose. Its same-currency pass skips
        # `v.currency != request.currency`; its cross-mesh pass skips
        # `v.currency == request.currency` and hands what is left to the
        # pathfinder, which builds swap + withdraw + bridge.
        return CapitalSnapshot(total_capital=total, venues=tuple(venues))


def build_simulated_treasury(
    *,
    capital: SimulatedVenueCapital,
    transfers: SimulatedTransferStore,
    clock: Clock,
    routes_path: str | Path,
    treasury_config_path: str | Path,
    protected_buffer: Decimal,
    currency_by_venue: dict[str, str],
    default_currency: str,
    idle_buffer: Decimal | None = None,
    min_transfer_usd: Decimal = Decimal(0),
) -> SimulatedTreasury:
    """Wire the simulator to the same route and policy files the live treasury reads, so a lane's fee,
    minimum and latency are the operator's numbers rather than a copy that can drift.
    """
    routes = load_rail_routes(json.loads(Path(routes_path).read_text()))
    raw = json.loads(Path(treasury_config_path).read_text())
    policy = RebalancePolicy(
        PolicyConfig(
            counterparty_cap_pct=Decimal(str(raw.get("counterparty_cap_pct", "0.90"))),
            rebalance_min_pct=Decimal(str(raw.get("rebalance_min_pct", "0.05"))),
            rebalance_min_abs=Decimal(str(raw.get("rebalance_min_abs", "50"))),
            per_venue_cap_pct={k: Decimal(str(v)) for k, v in (raw.get("per_venue_cap_pct") or {}).items()},
        )
    )
    return SimulatedTreasury(
        capital=capital,
        transfers=transfers,
        clock=clock,
        rails=routes.cost_table(),
        policy=policy,
        protected_buffer=protected_buffer,
        idle_buffer=idle_buffer,
        min_transfer_usd=min_transfer_usd,
        currency_by_venue=currency_by_venue,
        default_currency=default_currency,
    )
