"""Port: execute a mirror of a live trade, below the decision level."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class LiveMirrorIdentity:
    """What the mirror copies from the live row - verbatim, no judgement."""

    position_id: str
    symbol: Symbol
    long_exchange: Exchange
    short_exchange: Exchange
    long_quantity: Decimal  # positive, live verbatim
    short_quantity: Decimal  # positive magnitude, live verbatim


@dataclass(frozen=True, slots=True)
class Unquotable:
    """The sim could not price a leg. ``venue`` names the blind one."""

    venue: str


@dataclass(frozen=True, slots=True)
class MirrorOpened:
    position_id: str
    long_fill_price: Decimal
    short_fill_price: Decimal
    entry_fees_usd: Decimal
    opened_at: datetime
    already_existed: bool = False


@dataclass(frozen=True, slots=True)
class MirrorClosed:
    position_id: str
    long_exit_price: Decimal
    short_exit_price: Decimal
    funding_received_usd: Decimal
    fees_paid_usd: Decimal
    realized_pnl_usd: Decimal
    closed_at: datetime
    already_closed: bool = False


class MirroredExecution(Protocol):
    async def open_mirrored(self, identity: LiveMirrorIdentity) -> MirrorOpened | Unquotable: ...

    async def close_mirrored(self, position_id: str, live_reason: str) -> MirrorClosed | Unquotable | None: ...

    async def open_mirror_ids(self) -> list[str]: ...
