"""Port: append-only journal of refused entries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True, slots=True)
class EntryRejection:
    """One refused entry, with the numbers the decision was made on."""

    occurred_at: datetime
    symbol: str
    long_exchange: str
    short_exchange: str
    # RejectionReason enum value, e.g. "entry_basis_worse_than_expected".
    rejection: str
    # Free-form detail from the use case - the prefill check's string carries
    # the scan/fresh basis numbers, which exist nowhere else.
    detail: str | None
    score: Decimal | None
    scored_basis: Decimal | None


class EntryRejectionRecorder(Protocol):
    async def record(self, rejection: EntryRejection) -> None:
        """Append one refusal. Must never raise into the open path."""
        ...
