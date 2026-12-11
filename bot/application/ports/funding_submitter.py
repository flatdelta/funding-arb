"""FundingSubmitter port - bot-side ACL for the treasury intake."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from bot.domain.value_objects.symbol import Exchange


@dataclass(frozen=True, slots=True)
class FundingRequest:
    idempotency_key: str  # deterministic per (venue, hour) - see open_position
    dest_exchange: Exchange
    currency: str
    amount: Decimal
    ref: str = ""  # opaque correlation (e.g. symbol the bot tried to open)
    # Every venue of the entries this top-up is for, the destination and its
    # siblings alike.
    entry_venues: tuple[Exchange, ...] = ()


class FundingSubmitter(Protocol):
    """Fire-and-forget submit. Idempotent on idempotency_key by construction."""

    async def submit(self, request: FundingRequest) -> None: ...
