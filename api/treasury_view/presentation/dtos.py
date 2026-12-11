"""Response DTOs for treasury_view endpoints."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import Field

from api.api_platform.presentation.dtos import ApiResponseBase, money
from api.treasury_view.domain.views import CapitalView, FundingIntentView, TransferView, VenueInfo


class TransferItem(ApiResponseBase):
    transfer_id: str
    state: str = Field(description="Ledger state: reserved / in_flight / settled / released / failed ...")
    source_venue: str
    dest_venue: str
    currency: str
    received_currency: str = Field(description="Currency on the receiving side; differs from `currency` on swaps.")
    amount: str = Field(description="Amount SENT by the source, in `currency`.")
    amount_received: str | None = Field(
        description=("What actually arrived, in `received_currency`; null until settled.")
    )
    fee: str | None = Field(
        description=(
            "The fee the venue DECLARED, in `currency`; null until settled. Often 0 because venues embed the fee in transit - prefer amount - amount_received."
        )
    )
    rail_kind: str
    reason: str | None
    created_at: datetime
    updated_at: datetime | None
    intent_key: str | None = Field(
        default=None,
        description=(
            "Funding intent this leg belongs to (the transfer_id's prefix). Null means the leg has no parent intent - a rebalance or a manual sweep."
        ),
    )
    intent_status: str | None = Field(
        default=None,
        description="Parent intent status: fulfilled / rejected / expired / failed. Null when there is no parent.",
    )
    intent_outcome: str | None = Field(
        default=None,
        description=(
            "Parent chain verdict: delivered / partial / undelivered / covered_on_site / in_flight / rejected. `covered_on_site` explains a released leg: the intent was fulfilled without any hop settling, because the destination already held what the entry needed - render it next to the legs so a 4-second cancellation reads as an explanation, not an alarm."
        ),
    )

    @classmethod
    def from_view(cls, v: TransferView) -> TransferItem:
        return cls(
            transfer_id=v.transfer_id,
            state=v.state,
            source_venue=v.source_venue,
            dest_venue=v.dest_venue,
            currency=v.currency,
            received_currency=v.dst_currency,
            amount=money(v.amount),
            amount_received=(money(v.amount_received) if v.amount_received is not None else None),
            fee=(money(v.fee) if v.fee is not None else None),
            rail_kind=v.rail_kind,
            reason=v.reason,
            created_at=v.created_at,
            updated_at=v.updated_at,
            intent_key=v.intent_key,
            intent_status=v.intent_status,
            intent_outcome=v.intent_outcome,
        )


class TransfersResponse(ApiResponseBase):
    items: list[TransferItem]


class FundingIntentItem(ApiResponseBase):
    idempotency_key: str
    status: str
    dest_venue: str
    currency: str
    amount: str
    fees_total: str | None = Field(
        default=None,
        description=(
            "Delivery cost of this intent's chain so far: sum of (amount - amount_received) over its SETTLED hops, at USDT/USDC par."
        ),
    )
    reason: str | None = Field(default=None, description="Why the planner refused; set only when status=rejected.")
    outcome: str = Field(
        description=(
            "Did the MONEY arrive - use this, not `status`, which only says the request was accepted. delivered / partial / undelivered / in_flight / rejected."
        )
    )
    hops_total: int
    hops_settled: int
    stranded_at: str | None = Field(
        default=None,
        description=(
            "Venue where this chain last left money (the last settled hop's destination) - a statement about the chain, not about today's balance: a later chain may have picked those funds up already (bitget's 352.10 was reused hours later). Null when the intent delivered. UI wording: 'stopped at X', not 'sits at X'."
        ),
    )
    stranded_amount: str | None = Field(default=None, description="How much that hop delivered there.")
    created_at: datetime
    completed_at: datetime | None
    ref: str | None = Field(default=None, description='The intent tag as the bot submitted it, e.g. "open:ACEUSDT".')
    entry_symbol: str | None = Field(
        default=None,
        description="Symbol parsed from an open:<SYMBOL> tag on a kind=entry intent; null means the entry_* fields carry nothing.",
    )
    entry_outcome: str | None = Field(
        default=None,
        description=(
            "What happened after the money arrived - the question `outcome` stops short of: opened / not_opened / pending / no_attempts. Null for non-open intents and for chains that never delivered."
        ),
    )
    entry_position_id: str | None = Field(default=None, description="Set when entry_outcome=opened.")
    entry_opened_at: datetime | None = None
    entry_attempts: int = Field(default=0, description="Entry attempts recorded in the 24h window.")
    entry_last_rejection: str | None = Field(
        default=None,
        description='Last rejection inside the window, e.g. "SPREAD_TOO_SHALLOW". UI: "not opened: <this>".',
    )
    entry_last_attempt_at: datetime | None = None

    @classmethod
    def from_view(cls, v: FundingIntentView) -> FundingIntentItem:
        return cls(
            idempotency_key=v.idempotency_key,
            status=v.status,
            dest_venue=v.dest_venue,
            currency=v.currency,
            amount=money(v.amount),
            fees_total=(money(v.fees_total) if v.fees_total is not None else None),
            reason=v.reason,
            outcome=v.outcome,
            hops_total=v.hops_total,
            hops_settled=v.hops_settled,
            stranded_at=v.stranded_at,
            stranded_amount=(money(v.stranded_amount) if v.stranded_amount is not None else None),
            created_at=v.created_at,
            completed_at=v.completed_at,
            ref=v.ref,
            entry_symbol=v.entry_symbol,
            entry_outcome=v.entry_outcome,
            entry_position_id=v.entry_position_id,
            entry_opened_at=v.entry_opened_at,
            entry_attempts=v.entry_attempts,
            entry_last_rejection=v.entry_last_rejection,
            entry_last_attempt_at=v.entry_last_attempt_at,
        )


class FundingIntentsResponse(ApiResponseBase):
    items: list[FundingIntentItem]


class CapitalItem(ApiResponseBase):
    created_at: datetime
    venue: str
    currency: str
    total: str
    in_margin: str
    protected_buffer: str
    reserved: str
    in_flight_out: str
    reservable: str = Field(description="Idle capital lendable to other venues - denormalised by the writer.")
    degraded: bool

    @classmethod
    def from_view(cls, v: CapitalView) -> CapitalItem:
        return cls(
            created_at=v.created_at,
            venue=v.venue,
            currency=v.currency,
            total=money(v.total),
            in_margin=money(v.in_margin),
            protected_buffer=money(v.protected_buffer),
            reserved=money(v.reserved),
            in_flight_out=money(v.in_flight_out),
            reservable=money(v.reservable),
            degraded=v.degraded,
        )


class BalancesResponse(ApiResponseBase):
    """Latest snapshot per venue+currency, plus the grand total."""

    as_of: datetime | None = Field(description="Newest snapshot timestamp across venues; null when none exist yet.")
    total: str = Field(description="Sum of `total` across venues, as recorded - not recomputed client-side.")
    items: list[CapitalItem]

    @classmethod
    def from_views(cls, views: list[CapitalView]) -> BalancesResponse:
        return cls(
            as_of=max((v.created_at for v in views), default=None),
            total=money(sum((v.total for v in views), start=Decimal(0))),
            items=[CapitalItem.from_view(v) for v in views],
        )


class BalancesHistoryResponse(ApiResponseBase):
    items: list[CapitalItem]


class VenueItem(ApiResponseBase):
    venue: str = Field(description="Canonical id - use for joins/filters; frozen (lives in ledger history).")
    display_name: str = Field(
        description=(
            "Human name for UI. Exchanges echo their id; our own wallets get "
            "a readable label ('Own wallet (Arbitrum)' for `self`, 'Own wallet "
            "(Ethereum L1)' for `self_l1`)."
        )
    )
    kind: str = Field(description="'exchange' | 'own_wallet' (transit wallet between venues).")

    @classmethod
    def from_view(cls, v: VenueInfo) -> VenueItem:
        return cls(venue=v.venue, display_name=v.display_name, kind=v.kind)


class VenuesResponse(ApiResponseBase):
    """Display dictionary for every venue id the data mentions."""

    items: list[VenueItem]
