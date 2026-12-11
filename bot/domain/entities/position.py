"""Position - the aggregate root of the trading domain."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.domain.entities.position_types import (
    ExitReason,
    PositionId,
    PositionState,
)
from bot.domain.errors import (
    InvalidPositionTransitionError,
    InvalidQuantityError,
    PositionAlreadyClosedError,
)
from bot.domain.events.base import DomainEvent
from bot.domain.events.position_events import (
    BasisDiverged,
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import ExchangePair, Symbol
from shared.position_pnl import basis_leg_pnl


# Per-leg snapshot VO


@dataclass(frozen=True, slots=True)
class LegFill:
    """The outcome of filling one leg of a hedge - a value object stored by Position."""

    exchange: str  # lowercase, e.g. "binance"
    side: Side
    quantity: Quantity  # signed: long = +, short = -
    price: Price
    exchange_order_id: str | None = None
    reference_price: Price | None = None
    # Actual leverage the exchange set for this leg at open (captured from
    # SetLeverageResult). Drives the isolated-margin / pre_liq math.
    leverage: Decimal | None = None

    def __post_init__(self) -> None:
        if self.side is Side.LONG and not self.quantity.is_long:
            raise InvalidQuantityError(f"LONG leg must have positive quantity, got {self.quantity}")
        if self.side is Side.SHORT and not self.quantity.is_short:
            raise InvalidQuantityError(f"SHORT leg must have negative quantity, got {self.quantity}")

    @property
    def notional(self) -> Money:
        return self.price.notional(self.quantity)

    @property
    def slippage_pct(self) -> Decimal | None:
        """Execution slippage as a PnL impact percentage."""
        if self.reference_price is None or self.reference_price.value <= 0:
            return None
        ref = self.reference_price.value
        if self.side is Side.LONG:
            return (ref - self.price.value) / ref * Decimal(100)
        return (self.price.value - ref) / ref * Decimal(100)


# Aggregate root


class Position:
    """Aggregate root for a hedged position. Not a dataclass: we control state transitions and want
    identity semantics, not value semantics.
    """

    __slots__ = (
        "_close_branch",
        "_close_reason",
        "_closed_at",
        "_entry_slippage",
        "_events",
        "_fees_paid",
        "_funding_received",
        "_id",
        "_last_basis_divergence",
        "_long_exit_price",
        "_long_leg",
        "_opened_at",
        "_pair",
        "_short_exit_price",
        "_short_leg",
        "_state",
        "_symbol",
        "_unknown_resolution_reason",
    )

    def __init__(
        self,
        *,
        id: PositionId,
        symbol: Symbol,
        pair: ExchangePair,
    ) -> None:
        self._id = id
        self._symbol = symbol
        self._pair = pair
        self._state = PositionState.PENDING

        self._opened_at: datetime | None = None
        self._closed_at: datetime | None = None
        self._long_leg: LegFill | None = None
        self._short_leg: LegFill | None = None
        self._long_exit_price: Price | None = None
        self._short_exit_price: Price | None = None
        self._close_reason: ExitReason | None = None
        self._close_branch: str | None = None
        self._entry_slippage: SlippagePct | None = None
        self._funding_received: Money = Money.zero()
        self._fees_paid: Money = Money.zero()
        self._last_basis_divergence: SlippagePct | None = None
        self._unknown_resolution_reason: str | None = None

        self._events: list[DomainEvent] = []

    # Factory

    @classmethod
    def new(cls, *, symbol: Symbol, pair: ExchangePair) -> Position:
        """Create a brand-new PENDING position with a fresh identity."""
        return cls(id=PositionId.generate(), symbol=symbol, pair=pair)

    # Read-only accessors

    @property
    def id(self) -> PositionId:
        return self._id

    @property
    def symbol(self) -> Symbol:
        return self._symbol

    @property
    def pair(self) -> ExchangePair:
        return self._pair

    @property
    def state(self) -> PositionState:
        return self._state

    @property
    def opened_at(self) -> datetime | None:
        return self._opened_at

    @property
    def closed_at(self) -> datetime | None:
        return self._closed_at

    @property
    def long_leg(self) -> LegFill | None:
        return self._long_leg

    @property
    def short_leg(self) -> LegFill | None:
        return self._short_leg

    @property
    def close_reason(self) -> ExitReason | None:
        return self._close_reason

    @property
    def close_branch(self) -> str | None:
        """WHICH exit rule fired. Reasons are shared between rules (spread_decayed is both
        avg_apr_below_threshold and opportunity_cost); branches are not.
        """
        return self._close_branch

    @property
    def long_exit_price(self) -> Price | None:
        """Exit fill on the long leg; None until closed. Public because the shadow mirror re-reads
        stored closes (sim-execution port) - the close facts are part of the entity's story, not
        internals.
        """
        return self._long_exit_price

    @property
    def short_exit_price(self) -> Price | None:
        return self._short_exit_price

    @property
    def funding_received(self) -> Money:
        return self._funding_received

    @property
    def fees_paid(self) -> Money:
        """Cumulative fees paid so far (entry + any close fees recorded)."""
        return self._fees_paid

    @property
    def net_pnl(self) -> Money:  # pragma: no cover - convenience accessor for telegram render
        """Running-net view for open positions: funding accrued minus fees paid. Does not include basis
        PnL (which is unrealized until close).
        """
        return self._funding_received - self._fees_paid

    def unrealized_basis_pnl(
        self,
        *,
        long_current_price: Price,
        short_current_price: Price,
    ) -> Money:
        """Mark-to-market price-spread PnL given current quotes for both legs. Returns Money.zero() if
        the position has not yet opened (no fills).
        """
        if self._long_leg is None or self._short_leg is None:
            return Money.zero()

        long_pnl = basis_leg_pnl(
            entry=self._long_leg.price.value,
            current=long_current_price.value,
            qty=self._long_leg.quantity.value,
            side="long",
        )
        short_pnl = basis_leg_pnl(
            entry=self._short_leg.price.value,
            current=short_current_price.value,
            qty=self._short_leg.quantity.value,
            side="short",
        )
        return Money(long_pnl + short_pnl)

    def unrealized_net_pnl(
        self,
        *,
        long_current_price: Price,
        short_current_price: Price,
    ) -> Money:
        """Full mark-to-market net PnL: basis (unrealized) + funding (accumulated)
        - fees (paid). Mirrors ``realized_pnl()`` but with mid quotes substituted
        for exit fills.
        """
        basis = self.unrealized_basis_pnl(
            long_current_price=long_current_price,
            short_current_price=short_current_price,
        )
        return basis + self._funding_received - self._fees_paid

    # Execution slippage (entry-side, persisted on legs)

    def entry_slippage_long_pct(self) -> Decimal | None:
        """Slippage on the long leg as a percentage. None if unknown."""
        if self._long_leg is None:  # pragma: no cover - half-open guard
            return None
        return self._long_leg.slippage_pct

    def entry_slippage_short_pct(self) -> Decimal | None:
        if self._short_leg is None:  # pragma: no cover - half-open guard
            return None
        return self._short_leg.slippage_pct

    def entry_slippage_pnl_usd(self) -> Money | None:
        """Combined PnL impact of execution slippage in USD."""
        if (
            self._long_leg is None
            or self._short_leg is None
            or self._long_leg.reference_price is None
            or self._short_leg.reference_price is None
        ):
            return None
        long_ref = self._long_leg.reference_price.value
        short_ref = self._short_leg.reference_price.value
        long_fill = self._long_leg.price.value
        short_fill = self._short_leg.price.value
        qty = self._long_leg.quantity.abs
        pnl = (long_ref - long_fill) * qty + (short_fill - short_ref) * qty
        return Money(pnl)

    @property
    def is_open(self) -> bool:
        return self._state is PositionState.OPEN

    @property
    def is_closed(self) -> bool:
        return self._state is PositionState.CLOSED

    # State transitions

    def open(
        self,
        *,
        long_fill: LegFill,
        short_fill: LegFill,
        entry_slippage: SlippagePct,
        occurred_at: datetime,
    ) -> None:
        """Transition PENDING -> OPEN. Records both leg fills and entry slippage, emits PositionOpened
        event.
        """
        if self._state is not PositionState.PENDING:
            raise InvalidPositionTransitionError(current=self._state.value, requested="open")

        if long_fill.side is not Side.LONG:  # pragma: no cover - invariant guard; callers always pass LONG
            raise InvalidPositionTransitionError(current="long_fill.side != LONG", requested="open")
        if short_fill.side is not Side.SHORT:  # pragma: no cover - invariant guard; callers always pass SHORT
            raise InvalidPositionTransitionError(current="short_fill.side != SHORT", requested="open")
        if long_fill.exchange != self._pair.long_exchange.name:
            raise InvalidPositionTransitionError(
                current=f"long_fill.exchange={long_fill.exchange}",
                requested=f"pair.long_exchange={self._pair.long_exchange.name}",
            )
        if short_fill.exchange != self._pair.short_exchange.name:
            raise InvalidPositionTransitionError(
                current=f"short_fill.exchange={short_fill.exchange}",
                requested=f"pair.short_exchange={self._pair.short_exchange.name}",
            )

        if long_fill.quantity.abs != short_fill.quantity.abs:
            raise InvalidQuantityError(
                f"hedge imbalance: long {long_fill.quantity.abs} != short {short_fill.quantity.abs}"
            )

        self._long_leg = long_fill
        self._short_leg = short_fill
        self._entry_slippage = entry_slippage
        self._opened_at = occurred_at
        self._state = PositionState.OPEN

        self._events.append(
            PositionOpened(
                occurred_at=occurred_at,
                position_id=self._id.value,
                symbol=self._symbol,
                pair=self._pair,
                long_entry_price=long_fill.price,
                short_entry_price=short_fill.price,
                long_quantity=long_fill.quantity,
                short_quantity=short_fill.quantity,
                entry_slippage=entry_slippage,
            )
        )

    def record_basis_divergence(
        self,
        *,
        current_basis: SlippagePct,
        threshold: SlippagePct,
        occurred_at: datetime,
    ) -> None:
        """Signal that the hedge legs have drifted apart in price. This is a notification only - the
        decision to close is taken by the ExitPolicy domain service, not here.
        """
        if self._state is not PositionState.OPEN:
            raise InvalidPositionTransitionError(current=self._state.value, requested="record_basis_divergence")

        self._last_basis_divergence = current_basis

        self._events.append(
            BasisDiverged(
                occurred_at=occurred_at,
                position_id=self._id.value,
                symbol=self._symbol,
                current_basis=current_basis,
                threshold=threshold,
            )
        )

    def accrue_funding(
        self,
        *,
        exchange: str,
        amount: Money,
        occurred_at: datetime,
    ) -> None:
        """Record a funding payment on one leg."""
        if self._state is not PositionState.OPEN:
            raise InvalidPositionTransitionError(current=self._state.value, requested="accrue_funding")

        self._funding_received = self._funding_received + amount

        self._events.append(
            FundingAccrued(
                occurred_at=occurred_at,
                position_id=self._id.value,
                symbol=self._symbol,
                exchange=exchange,
                amount=amount,
            )
        )

    def record_fees(
        self,
        *,
        amount: Money,
        occurred_at: datetime,
    ) -> None:
        """Add a fee payment (entry or exit) to the running total."""
        if self._state is not PositionState.OPEN:  # pragma: no cover - invariant guard; record_fees only on open
            raise InvalidPositionTransitionError(current=self._state.value, requested="record_fees")

        self._fees_paid = self._fees_paid + amount

    def close(
        self,
        *,
        long_exit_price: Price,
        short_exit_price: Price,
        reason: ExitReason,
        occurred_at: datetime,
        branch: str | None = None,
    ) -> None:
        """Transition OPEN -> CLOSED. Computes realized PnL and emits event."""
        if self._state is PositionState.CLOSED:
            raise PositionAlreadyClosedError(f"position {self._id} is already closed")
        if self._state is not PositionState.OPEN:
            raise InvalidPositionTransitionError(current=self._state.value, requested="close")

        assert self._opened_at is not None  # guaranteed by state machine
        if occurred_at < self._opened_at:
            raise InvalidPositionTransitionError(
                current=f"opened_at={self._opened_at}",
                requested=f"close at earlier time {occurred_at}",
            )

        self._long_exit_price = long_exit_price
        self._short_exit_price = short_exit_price
        self._close_reason = reason
        self._close_branch = branch
        self._closed_at = occurred_at
        self._state = PositionState.CLOSED

        self._events.append(
            PositionClosed(
                occurred_at=occurred_at,
                position_id=self._id.value,
                symbol=self._symbol,
                reason=reason.value,
                long_exit_price=long_exit_price,
                short_exit_price=short_exit_price,
                basis_pnl=self.basis_pnl(),
                funding_received=self._funding_received,
                fees_paid=self._fees_paid,
                realized_pnl=self.realized_pnl(),
            )
        )

    def mark_failed(self, *, occurred_at: datetime) -> None:
        """Mark a position as FAILED - terminal state for a deterministic failure to open (e.g. one leg
        rejected by exchange and rollback succeeded, or we have a half-open where we know exactly
        which legs are filled and chose not to proceed).
        """
        if self._state is not PositionState.PENDING:
            raise InvalidPositionTransitionError(current=self._state.value, requested="mark_failed")
        self._state = PositionState.FAILED
        self._closed_at = occurred_at

    def mark_unknown(self, *, occurred_at: datetime) -> None:
        """Mark a position as UNKNOWN - non-deterministic failure during open (transport error,
        timeout) where we do not know the true leg state on the exchange. No further state
        transitions from a use case are allowed until reconciliation resolves this: the reconciler
        will either resurrect to OPEN (both legs found) or transition to FAILED (confirmed not
        live).
        """
        if self._state is not PositionState.PENDING:
            raise InvalidPositionTransitionError(current=self._state.value, requested="mark_unknown")
        self._state = PositionState.UNKNOWN
        self._closed_at = occurred_at

    def resolve_unknown_to_failed(self, *, occurred_at: datetime, reason: str) -> None:
        """UNKNOWN -> FAILED. Called by the reconciliation loop when the exchange confirms the position
        never went live (all its Orders resolved to REJECTED / NOT_FOUND / CANCELLED).
        """
        if self._state is not PositionState.UNKNOWN:
            raise InvalidPositionTransitionError(current=self._state.value, requested="resolve_unknown_to_failed")
        self._state = PositionState.FAILED
        self._closed_at = occurred_at
        self._unknown_resolution_reason = reason

    # Derived values

    def basis_pnl(self) -> Money:
        """Pure price-spread PnL on both legs at close (not including funding or fees). Returns zero if
        not yet closed.
        """
        if not self.is_closed:
            return Money.zero()

        assert self._long_leg is not None
        assert self._short_leg is not None
        assert self._long_exit_price is not None
        assert self._short_exit_price is not None

        # Long leg: profit = (exit - entry) * qty
        long_pnl = (self._long_exit_price.value - self._long_leg.price.value) * self._long_leg.quantity.abs
        # Short leg: profit = (entry - exit) * qty
        short_pnl = (self._short_leg.price.value - self._short_exit_price.value) * self._short_leg.quantity.abs

        return Money(long_pnl + short_pnl)

    def realized_pnl(self) -> Money:
        """PnL at close, net of all recorded fees. Includes basis PnL on both legs + accumulated
        funding - fees paid.
        """
        if not self.is_closed:
            return Money.zero()
        return self.basis_pnl() + self._funding_received - self._fees_paid

    def hold_duration_hours(self, *, now: datetime) -> Decimal:
        """How long the position has been open (or was open, if closed). Zero if not yet opened."""
        if self._opened_at is None:
            return Decimal(0)
        until = self._closed_at if self._closed_at is not None else now
        delta = until - self._opened_at
        return Decimal(delta.total_seconds()) / Decimal(3600)

    # Event accumulator

    def pull_events(self) -> list[DomainEvent]:
        """Return and clear the list of events accumulated since last pull."""
        events = self._events
        self._events = []
        return events

    # Identity-based equality

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Position):
            return NotImplemented
        return self._id == other._id

    def __hash__(self) -> int:
        return hash(self._id)

    def __repr__(self) -> str:  # pragma: no cover - debug repr
        return f"Position(id={self._id}, symbol={self._symbol}, state={self._state.value}, pair={self._pair})"
