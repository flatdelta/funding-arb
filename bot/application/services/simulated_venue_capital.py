"""SimulatedVenueCapital - dry_run's books, one balance per venue."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal

from bot.application.dto.balance import Balance
from bot.application.ports.simulated_transfers import SimulatedTransferStore
from bot.application.ports.venue_capital import VenueCash, VenueCashReader
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange


class SimulatedVenueCapital:
    def __init__(
        self,
        *,
        reader: VenueCashReader,
        seeds: Mapping[str, Decimal],
        epoch: datetime,
        transfers: SimulatedTransferStore | None = None,
        default_seed: Decimal = Decimal(0),
        ttl_seconds: float = 15.0,
    ) -> None:
        self._reader = reader
        self._seeds = dict(seeds)
        # The moment the seeds describe. Cash before it belongs to a balance we
        # did not seed from, so counting it would charge a venue its whole past
        # against a present-day seed.
        self._epoch = epoch
        self._default_seed = default_seed
        self._ttl = timedelta(seconds=ttl_seconds)
        self._cash: dict[str, VenueCash] = {}
        self._read_at: datetime | None = None
        self._transfers = transfers
        self._adjustments: dict[str, Decimal] = {}

    def venues(self) -> list[str]:
        """Every venue these books know about: seeded, traded, or credited."""
        return sorted(set(self._seeds) | set(self._cash) | set(self._adjustments))

    async def refresh(self, at: datetime) -> None:
        self._cash = await self._reader.per_venue(self._epoch)
        if self._transfers is not None:
            # Anything that has arrived by now becomes part of the books before
            # any balance is read, so they never show money in flight.
            await self._transfers.settle_due(at)
            # From the epoch, like the cash: a transfer planned before the seed
            # moment is part of the seed, not a correction to it.
            self._adjustments = await self._transfers.net_adjustments(at, since=self._epoch)
        self._read_at = at

    async def _cash_for(self, venue: str, at: datetime) -> VenueCash:
        # The caller's own clock, not the process's: one query a tick, and no
        # wall-clock import in the application layer.
        if self._read_at is None or at - self._read_at > self._ttl:
            await self.refresh(at)
        return self._cash.get(venue, VenueCash())

    def invalidate(self) -> None:
        """Force the next read to go back to the rows. Called when a movement is planned: the money
        leaves the source at once, not on the next cache expiry.
        """
        self._read_at = None

    def seed_of(self, venue: str) -> Decimal:
        return self._seeds.get(venue, self._default_seed)

    async def balance(self, exchange: Exchange, *, at: datetime) -> Balance:
        return await self.balance_by_name(exchange.name, at=at)

    async def balance_by_name(self, venue: str, *, at: datetime) -> Balance:
        exchange = Exchange(venue)
        cash = await self._cash_for(venue, at)
        equity = self.seed_of(venue) + cash.realised + self._adjustments.get(venue, Decimal(0))
        # A venue can be drawn below its own margin: that is a blown venue, and
        # showing it as zero free would hide it from the gate that must see it.
        return Balance(
            exchange=exchange,
            total_equity=Money(equity),
            used_margin=Money(cash.used_margin),
            free_margin=Money(equity - cash.used_margin),
            timestamp=at,
        )
