"""What a venue's simulated balance is made of."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True, slots=True)
class VenueCash:
    """Everything one venue's balance is built from, in USD."""

    realised_basis: Decimal = Decimal(0)  # closed legs: (exit - entry) x qty, signed by side
    funding: Decimal = Decimal(0)  # settled on this venue's legs (per-leg ledger)
    fees: Decimal = Decimal(0)  # charged by this venue on our fills
    used_margin: Decimal = Decimal(0)  # open legs' notional / leverage

    @property
    def realised(self) -> Decimal:
        """Cash the venue's own legs have produced since the seed."""
        return self.realised_basis + self.funding - self.fees


class VenueCashReader(Protocol):
    async def per_venue(self, since: datetime) -> dict[str, VenueCash]:
        """One row per venue, counting only what happened at or after `since`."""
        ...
