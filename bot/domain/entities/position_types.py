"""Supporting types for the Position aggregate."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from bot.domain.errors import InvalidSymbolError


# Identity


@dataclass(frozen=True, slots=True, order=True)
class PositionId:
    """Identity for a Position aggregate."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise InvalidSymbolError("position id must be non-empty")
        # Accept any non-empty string (ULID, UUID, etc.); canonicalize lowercase.
        object.__setattr__(self, "value", self.value.strip().lower())

    @classmethod
    def generate(cls) -> PositionId:
        """Generate a fresh UUID4-based identity."""
        return cls(str(uuid.uuid4()))

    def __str__(self) -> str:
        return self.value


# Lifecycle state machine


class PositionState(StrEnum):
    """Minimal state machine for a hedged position."""

    PENDING = "pending"
    OPEN = "open"
    CLOSED = "closed"
    FAILED = "failed"
    UNKNOWN = "unknown"


# Why a position closed


class ExitReason(StrEnum):
    """Reason tag attached to a close event."""

    ENTRY_SIGNAL = "entry_signal"  # opens also record this; unused on close
    BASIS_DIVERGED = "basis_diverged"  # emergency exit due to hedge dislocation
    SPREAD_REVERSED = "spread_reversed"  # funding now paying from us
    SPREAD_DECAYED = "spread_decayed"  # below keep-holding threshold
    RATE_STOP_LOSS = "rate_stop_loss"  # rolling funding became unprofitable
    MAX_HOLD_EXCEEDED = "max_hold_exceeded"
    TAKE_PROFIT = "take_profit"  # unrealized PnL >= TP threshold (% of leg notional)
    MANUAL = "manual"  # operator-initiated close
    LIQUIDITY_LOST = "liquidity_lost"  # one leg's book thinned out
    LIQUIDATED = "liquidated"  # per-leg margin exhausted (backtester-only)
