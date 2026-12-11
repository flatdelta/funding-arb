"""Shared capital value objects + the CapitalRegistry projection."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class VenueCapital:
    """Capital on one venue+currency and how much may back a new outbound transfer."""

    venue: str
    total: Decimal
    currency: str = "USDC"
    in_margin: Decimal = Decimal(0)
    protected_buffer: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)
    in_flight_out: Decimal = Decimal(0)
    degraded: bool = False

    @property
    def reservable(self) -> Decimal:
        """Idle capital lendable to other venues - net of margin, the untouchable per-leg protected
        buffer, outstanding reservations, and in-flight money (subtracted even if the exchange still
        shows it: trust the ledger). Never negative.
        """
        free = self.total - self.in_margin - self.protected_buffer - self.reserved - self.in_flight_out
        return free if free > 0 else Decimal(0)


@dataclass(frozen=True, slots=True)
class CapitalSnapshot:
    total_capital: Decimal
    venues: tuple[VenueCapital, ...]

    def venue(self, name: str, currency: str = "USDC") -> VenueCapital | None:
        for v in self.venues:
            if v.venue == name and v.currency == currency:
                return v
        return None


# #
# Gathered facts (projection inputs)
@dataclass(frozen=True, slots=True)
class VenueBalance:
    """Exchange-reported balance on a venue+currency, with its observation time."""

    venue: str
    currency: str
    total: Decimal
    observed_at: datetime
    in_margin: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class LegMargin:
    """Margin locked by one open (or closing) position leg, from the bot."""

    venue: str
    currency: str
    margin: Decimal
    closing: bool = False


@dataclass(frozen=True, slots=True)
class LedgerPosition:
    """Per-venue+currency reserved and in-flight amounts, from the TransferLedger."""

    venue: str
    currency: str
    reserved: Decimal
    in_flight_out: Decimal


def project_snapshot(
    *,
    balances: Iterable[VenueBalance],
    ledger: Iterable[LedgerPosition],
    now: datetime,
    staleness: timedelta,
    protected_buffers: Mapping[str, Decimal] | None = None,
) -> CapitalSnapshot:
    """Compose a CapitalSnapshot from gathered facts. Pure - no I/O."""
    buffers = protected_buffers or {}

    reserved_by: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    inflight_by: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    for pos in ledger:
        reserved_by[(pos.venue, pos.currency)] += pos.reserved
        inflight_by[(pos.venue, pos.currency)] += pos.in_flight_out

    venues: list[VenueCapital] = []
    total_capital = Decimal(0)
    for bal in balances:
        key = (bal.venue, bal.currency)
        venues.append(
            VenueCapital(
                venue=bal.venue,
                currency=bal.currency,
                total=bal.total,
                in_margin=bal.in_margin,
                protected_buffer=buffers.get(bal.venue, Decimal(0)),
                reserved=reserved_by[key],
                in_flight_out=inflight_by[key],
                degraded=(now - bal.observed_at) > staleness,
            )
        )
        total_capital += bal.total

    return CapitalSnapshot(total_capital=total_capital, venues=tuple(venues))


__all__ = [
    "CapitalSnapshot",
    "LedgerPosition",
    "LegMargin",
    "VenueBalance",
    "VenueCapital",
    "project_snapshot",
]
