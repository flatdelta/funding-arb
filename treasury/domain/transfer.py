"""Transfer aggregate - the TransferLedger domain core."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import ClassVar


class TransferState(Enum):
    RESERVED = "reserved"
    IN_FLIGHT = "in_flight"
    SETTLED = "settled"
    FAILED = "failed"
    FROZEN = "frozen"
    RELEASED = "released"


_TERMINAL = frozenset({TransferState.SETTLED, TransferState.FAILED, TransferState.FROZEN, TransferState.RELEASED})


class TreasuryError(Exception):
    """Base for all treasury domain errors."""


class IllegalTransitionError(TreasuryError):
    """Raised when a state transition is not permitted from the current state."""


class InvalidTransferError(TreasuryError):
    """Raised when a transfer would be created with invalid parameters."""


class InsufficientReservableError(TreasuryError):
    """Raised when a reservation would exceed the source venue's reservable limit."""


class TransferNotFoundError(TreasuryError):
    """Raised when a transition targets a transfer id that does not exist."""


# #
# Domain events
@dataclass(frozen=True, slots=True)
class TransferReserved:
    releases_reservation: ClassVar[bool] = False
    transfer_id: str
    idempotency_key: str
    source_venue: str
    dest_venue: str
    amount: Decimal
    currency: str
    reason: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class TransferDispatched:
    releases_reservation: ClassVar[bool] = False
    transfer_id: str
    rail_ref: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class TransferSettled:
    releases_reservation: ClassVar[bool] = False
    transfer_id: str
    observed_amount: Decimal
    fee: Decimal
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class TransferFailed:
    releases_reservation: ClassVar[bool] = True
    transfer_id: str
    reason: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class TransferFrozen:
    releases_reservation: ClassVar[bool] = False
    transfer_id: str
    reason: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class TransferReleased:
    releases_reservation: ClassVar[bool] = True
    transfer_id: str
    occurred_at: datetime


TransferEvent = (
    TransferReserved | TransferDispatched | TransferSettled | TransferFailed | TransferFrozen | TransferReleased
)


# #
# Aggregate
class Transfer:
    """Mutable aggregate root guarding the transfer state machine."""

    __slots__ = (
        "_amount",
        "_chain_id",
        "_currency",
        "_dest_venue",
        "_dst_currency",
        "_events",
        "_fee",
        "_idempotency_key",
        "_observed_amount",
        "_predecessor_transfer_id",
        "_rail_kind",
        "_rail_ref",
        "_reason",
        "_source_venue",
        "_state",
        "_transfer_id",
    )

    def __init__(
        self,
        *,
        transfer_id: str,
        idempotency_key: str,
        source_venue: str,
        dest_venue: str,
        amount: Decimal,
        currency: str,
        reason: str,
        dst_currency: str = "",
        rail_kind: str = "withdraw",
        predecessor_transfer_id: str | None = None,
        chain_id: str | None = None,
    ) -> None:
        self._transfer_id = transfer_id
        self._idempotency_key = idempotency_key
        self._source_venue = source_venue
        self._dest_venue = dest_venue
        self._amount = amount
        self._currency = currency
        self._dst_currency = dst_currency or currency
        self._rail_kind = rail_kind
        self._predecessor_transfer_id = predecessor_transfer_id
        self._chain_id = chain_id
        self._reason = reason
        self._state = TransferState.RESERVED
        self._rail_ref: str | None = None
        self._observed_amount: Decimal | None = None
        self._fee: Decimal | None = None
        self._events: list[TransferEvent] = []

    # -- factory ----------------------------------------------------------- #
    @classmethod
    def reserve(
        cls,
        *,
        transfer_id: str,
        idempotency_key: str,
        source_venue: str,
        dest_venue: str,
        amount: Decimal,
        currency: str,
        reason: str,
        at: datetime,
        dst_currency: str = "",
        rail_kind: str = "withdraw",
        predecessor_transfer_id: str | None = None,
        chain_id: str | None = None,
    ) -> Transfer:
        if amount <= 0:
            raise InvalidTransferError(f"amount must be positive, got {amount}")
        if source_venue == dest_venue and rail_kind != "swap":
            raise InvalidTransferError(f"source and dest venue must differ, got {source_venue}")
        if not currency:
            raise InvalidTransferError("currency must be non-empty")
        t = cls(
            transfer_id=transfer_id,
            idempotency_key=idempotency_key,
            source_venue=source_venue,
            dest_venue=dest_venue,
            amount=amount,
            currency=currency,
            reason=reason,
            dst_currency=dst_currency,
            rail_kind=rail_kind,
            predecessor_transfer_id=predecessor_transfer_id,
            chain_id=chain_id,
        )
        t._emit(
            TransferReserved(
                transfer_id=transfer_id,
                idempotency_key=idempotency_key,
                source_venue=source_venue,
                dest_venue=dest_venue,
                amount=amount,
                currency=currency,
                reason=reason,
                occurred_at=at,
            )
        )
        return t

    @classmethod
    def rehydrate(
        cls,
        *,
        transfer_id: str,
        idempotency_key: str,
        source_venue: str,
        dest_venue: str,
        amount: Decimal,
        currency: str,
        reason: str,
        state: TransferState,
        rail_ref: str | None,
        observed_amount: Decimal | None,
        fee: Decimal | None,
        dst_currency: str = "",
        rail_kind: str = "withdraw",
        predecessor_transfer_id: str | None = None,
        chain_id: str | None = None,
    ) -> Transfer:
        """Reconstruct a persisted transfer from stored state, emitting no events."""
        t = cls(
            transfer_id=transfer_id,
            idempotency_key=idempotency_key,
            source_venue=source_venue,
            dest_venue=dest_venue,
            amount=amount,
            currency=currency,
            reason=reason,
            dst_currency=dst_currency,
            rail_kind=rail_kind,
            predecessor_transfer_id=predecessor_transfer_id,
            chain_id=chain_id,
        )
        t._state = state
        t._rail_ref = rail_ref
        t._observed_amount = observed_amount
        t._fee = fee
        return t

    # -- transitions ------------------------------------------------------- #
    def mark_dispatched(self, *, rail_ref: str, at: datetime) -> None:
        self._require(TransferState.RESERVED)
        self._state = TransferState.IN_FLIGHT
        self._rail_ref = rail_ref
        self._emit(TransferDispatched(transfer_id=self._transfer_id, rail_ref=rail_ref, occurred_at=at))

    def resize_to(self, amount: Decimal) -> None:
        """Shrink a still-RESERVED chained hop to what its predecessor delivered."""
        self._require(TransferState.RESERVED)
        if amount <= 0:
            raise ValueError(f"resize_to needs a positive amount, got {amount}")
        if amount > self._amount:
            raise ValueError(f"resize_to may only shrink: {amount} > {self._amount}")
        self._amount = amount

    def mark_settled(self, *, observed_amount: Decimal, fee: Decimal, at: datetime) -> None:
        self._require(TransferState.IN_FLIGHT)
        self._state = TransferState.SETTLED
        self._observed_amount = observed_amount
        self._fee = fee
        self._emit(
            TransferSettled(
                transfer_id=self._transfer_id,
                observed_amount=observed_amount,
                fee=fee,
                occurred_at=at,
            )
        )

    def mark_failed(self, *, reason: str, at: datetime) -> None:
        self._require(TransferState.IN_FLIGHT)
        self._state = TransferState.FAILED
        self._emit(TransferFailed(transfer_id=self._transfer_id, reason=reason, occurred_at=at))

    def mark_frozen(self, *, reason: str, at: datetime) -> None:
        self._require(TransferState.RESERVED, TransferState.IN_FLIGHT)
        self._state = TransferState.FROZEN
        self._emit(TransferFrozen(transfer_id=self._transfer_id, reason=reason, occurred_at=at))

    def release(self, *, at: datetime) -> None:
        self._require(TransferState.RESERVED)
        self._state = TransferState.RELEASED
        self._emit(TransferReleased(transfer_id=self._transfer_id, occurred_at=at))

    # -- guards / events --------------------------------------------------- #
    def _require(self, *allowed: TransferState) -> None:
        if self._state not in allowed:
            raise IllegalTransitionError(
                f"transfer {self._transfer_id} is {self._state.value}; expected one of {[s.value for s in allowed]}"
            )

    def _emit(self, event: TransferEvent) -> None:
        self._events.append(event)

    def pull_events(self) -> list[TransferEvent]:
        """Return and clear uncommitted events (drained by the outbox writer)."""
        drained = self._events
        self._events = []
        return drained

    # -- read-only state --------------------------------------------------- #
    @property
    def transfer_id(self) -> str:
        return self._transfer_id

    @property
    def idempotency_key(self) -> str:
        return self._idempotency_key

    @property
    def state(self) -> TransferState:
        return self._state

    @property
    def source_venue(self) -> str:
        return self._source_venue

    @property
    def dest_venue(self) -> str:
        return self._dest_venue

    @property
    def amount(self) -> Decimal:
        return self._amount

    @property
    def currency(self) -> str:
        return self._currency

    @property
    def rail_ref(self) -> str | None:
        return self._rail_ref

    @property
    def observed_amount(self) -> Decimal | None:
        return self._observed_amount

    @property
    def fee(self) -> Decimal | None:
        return self._fee

    @property
    def is_terminal(self) -> bool:
        return self._state in _TERMINAL

    @property
    def dst_currency(self) -> str:
        """Destination currency. Equals ``currency`` for WITHDRAW hops; differs on SWAP hops where the
        rail converts currency on the same venue.
        """
        return self._dst_currency

    @property
    def rail_kind(self) -> str:
        return self._rail_kind

    @property
    def predecessor_transfer_id(self) -> str | None:
        """If set, this transfer is part of a multi-hop chain and must wait for the predecessor to
        reach SETTLED before dispatch. The rail-event handler unblocks via ``find_blocked_by``.
        """
        return self._predecessor_transfer_id

    @property
    def chain_id(self) -> str | None:
        """Optional chain grouping for observability + cascade-release."""
        return self._chain_id

    @property
    def is_blocked_on_predecessor(self) -> bool:
        """True when this transfer cannot be dispatched yet because its predecessor hasn't reached
        SETTLED. Pre-B.5b transfers (no predecessor) always return False.
        """
        return self._predecessor_transfer_id is not None and self._state is TransferState.RESERVED
