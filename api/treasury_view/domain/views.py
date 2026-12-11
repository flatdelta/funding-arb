"""Read-side views for the treasury module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class TransferView:
    """One row of the transfer ledger, as the saga recorded it."""

    transfer_id: str
    state: str
    source_venue: str
    dest_venue: str
    currency: str
    # Currency on the RECEIVING side - differs from ``currency`` on swap hops,
    # where a received amount without its currency is a number, not a fact.
    dst_currency: str
    amount: Decimal
    # What actually arrived, written by settle() from the confirmation event.
    # None until the hop settles.
    amount_received: Decimal | None
    # What the venue DECLARED as its fee.
    fee: Decimal | None
    rail_kind: str
    reason: str | None
    created_at: datetime
    updated_at: datetime | None
    # The funding intent this leg was planned for, and that intent's own
    # verdict - so a ``released`` leg can be read next to the reason it was
    # released. None means the leg has no parent intent (a rebalance or a
    # manual sweep), not "parent unknown".
    intent_key: str | None = None
    intent_status: str | None = None
    # The chain verdict from ``v_api_treasury_funding_intents.outcome``, read,
    # never recomputed. ``covered_on_site`` is the one that turns a
    # cancelled-looking leg into an explanation: the intent was fulfilled
    # without a single hop settling, because the destination already held what
    # the entry needed.
    intent_outcome: str | None = None


@dataclass(frozen=True, slots=True)
class FundingIntentView:
    """One funding intent - the bot-facing half of the saga."""

    idempotency_key: str
    status: str
    dest_venue: str
    currency: str
    amount: Decimal
    # Delivery cost of the intent's chain so far: SUM(amount - amount_received)
    # over its SETTLED hops, at USDT/USDC par.
    fees_total: Decimal | None
    # Why the planner refused. Only set for status="rejected".
    reason: str | None
    # Did the MONEY arrive - the answer `status` cannot give (it describes the
    # intake of the request). See migration 0016: rejected / in_flight /
    # delivered / partial / undelivered.
    outcome: str
    hops_total: int
    hops_settled: int
    # Where a non-delivering chain physically left the money: the last settled
    # hop's destination and what it delivered. None when the intent delivered -
    # an intermediate hop is not "stranded".
    stranded_at: str | None
    stranded_amount: Decimal | None
    created_at: datetime
    completed_at: datetime | None
    # The intent's tag as the bot submitted it (e.g. "open:ACEUSDT").
    ref: str | None
    # Symbol parsed from an ``open:<SYMBOL>`` tag on a kind='entry' intent;
    # None means the entry_* fields below carry nothing.
    entry_symbol: str | None
    # What happened after the money arrived - the question `outcome` stops
    # short of (migration 0017): opened / not_opened / pending / no_attempts.
    # None for non-open intents and for chains that never delivered.
    entry_outcome: str | None
    entry_position_id: str | None
    entry_opened_at: datetime | None
    entry_attempts: int
    entry_last_rejection: str | None
    entry_last_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class VenueInfo:
    """One venue identity for the display dictionary."""

    venue: str
    display_name: str
    kind: str


@dataclass(frozen=True, slots=True)
class CapitalView:
    """One venue+currency of a capital snapshot."""

    created_at: datetime
    venue: str
    currency: str
    total: Decimal
    in_margin: Decimal
    protected_buffer: Decimal
    reserved: Decimal
    in_flight_out: Decimal
    reservable: Decimal
    degraded: bool
