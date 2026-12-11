"""Wire shapes for the simulated-capital endpoints."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from api.api_platform.presentation.dtos import money
from api.capital_view.infrastructure.capital_reader import CapitalSummary, MovementView, VenueCapitalView


class VenueCapitalItem(BaseModel):
    venue: str
    seed_usd: str
    realised_usd: str
    transferred_usd: str
    used_margin_usd: str
    equity_usd: str
    free_margin_usd: str

    @classmethod
    def from_view(cls, v: VenueCapitalView) -> VenueCapitalItem:
        return cls(
            venue=v.venue,
            seed_usd=money(v.seed),
            realised_usd=money(v.realised),
            transferred_usd=money(v.transferred),
            used_margin_usd=money(v.used_margin),
            equity_usd=money(v.equity),
            free_margin_usd=money(v.free),
        )


class CapitalResponse(BaseModel):
    """`epoch` is the moment the seeds describe; everything since is the bot's own doing."""

    epoch: datetime
    total_equity_usd: str
    total_used_margin_usd: str
    venues: list[VenueCapitalItem]

    @classmethod
    def from_summary(cls, summary: CapitalSummary) -> CapitalResponse:
        return cls(
            epoch=summary.epoch,
            total_equity_usd=money(summary.total_equity),
            total_used_margin_usd=money(summary.total_used),
            venues=[VenueCapitalItem.from_view(v) for v in summary.venues],
        )


class MovementItem(BaseModel):
    id: str
    idempotency_key: str
    source_venue: str
    dest_venue: str
    currency: str
    sent_usd: str
    delivered_usd: str
    cost_usd: str
    hops: int
    state: str
    planned_at: datetime
    arrives_at: datetime
    settled_at: datetime | None
    symbol: str | None

    @classmethod
    def from_view(cls, v: MovementView) -> MovementItem:
        return cls(
            id=v.id,
            idempotency_key=v.idempotency_key,
            source_venue=v.source_venue,
            dest_venue=v.dest_venue,
            currency=v.currency,
            sent_usd=money(v.sent),
            delivered_usd=money(v.delivered),
            cost_usd=money(v.cost),
            hops=v.hops,
            state=v.state,
            planned_at=v.planned_at,
            arrives_at=v.arrives_at,
            settled_at=v.settled_at,
            symbol=v.symbol,
        )


class MovementsResponse(BaseModel):
    items: list[MovementItem]
    total_sent_usd: str
    total_cost_usd: str
