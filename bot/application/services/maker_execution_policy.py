from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


# Shared DTOs


@dataclass(frozen=True, slots=True)
class MakerCapabilities:
    """Per-venue capability snapshot, resolved by the executor from the `ExchangeProfile` and passed
    into the policy. Keeping it as a DTO rather than reading the profile inside policy keeps the
    policy framework-independent and trivially testable.
    """

    post_only_supported: bool
    default_offset_bps: Decimal
    default_timeout_sec: int
    supports_partial_cancel: bool = True
    min_notional_usd: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Quote:
    """Top-of-book snapshot at a venue. Tz-aware UTC."""

    bid: Decimal
    ask: Decimal
    mid: Decimal
    ts: datetime

    def __post_init__(self) -> None:
        if self.bid <= 0 or self.ask <= 0 or self.mid <= 0:
            raise ValueError(f"Quote prices must be positive (bid={self.bid}, ask={self.ask}, mid={self.mid})")
        if self.bid > self.ask:
            raise ValueError(f"Crossed quote: bid {self.bid} > ask {self.ask}")
        if self.ts.tzinfo is None:
            raise ValueError("Quote.ts must be timezone-aware")


@dataclass(frozen=True, slots=True)
class LegSpec:
    """Description of the leg to execute. Mirrors the subset of `OrderRequest` the policy needs."""

    side: Side
    symbol: Symbol
    exchange: Exchange
    quantity: Quantity
    reduce_only: bool = False


@dataclass(frozen=True, slots=True)
class MakerConfig:
    """Global maker-execution tuning (per-bot, not per-leg)."""

    enabled: bool = True
    fallback_to_market: bool = True
    hedge_sync_strict: bool = False
    hedge_sync_extra_timeout_sec: int = 2


@dataclass(frozen=True, slots=True)
class FillEvent:
    """One atomic fill slice - could be the entire order or one of many partial fills."""

    price: Decimal
    qty: Decimal
    fee_usd: Decimal
    fee_currency: str
    is_maker: bool
    exchange_fill_id: str
    ts: datetime

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError(f"FillEvent.qty must be positive (got {self.qty})")
        if self.price <= 0:
            raise ValueError(f"FillEvent.price must be positive (got {self.price})")
        if self.ts.tzinfo is None:
            raise ValueError("FillEvent.ts must be timezone-aware")


class LegStatus(StrEnum):
    PENDING = "pending"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Output of `plan_placement`. The executor reads these fields to construct an OrderRequest and
    start its state machine.
    """

    order_type: Literal["limit", "market"]
    limit_price: Price | None
    post_only: bool
    timeout_sec: int
    fallback_strategy: Literal["market", "none"]

    def __post_init__(self) -> None:
        if self.order_type == "limit" and self.limit_price is None:
            raise ValueError("LIMIT ExecutionPlan requires limit_price")
        if self.order_type == "market" and (self.post_only or self.limit_price is not None):
            raise ValueError("MARKET ExecutionPlan must not carry post_only or limit_price")


@dataclass(frozen=True, slots=True)
class LegState:
    """Snapshot of one leg's execution state, supplied to `decide_next_step` and `hedge_sync_override`.
    Composed by the executor from its own accumulated fills + elapsed-clock + sibling knowledge.
    """

    fills: tuple[FillEvent, ...]
    elapsed_sec: float
    plan: ExecutionPlan
    status: LegStatus
    requested_qty: Decimal
    sibling_filled: bool = False

    def __post_init__(self) -> None:
        if self.requested_qty <= 0:
            raise ValueError(f"LegState.requested_qty must be positive (got {self.requested_qty})")

    @property
    def filled_qty(self) -> Decimal:
        return sum((f.qty for f in self.fills), start=Decimal(0))

    @property
    def remaining_qty(self) -> Decimal:
        return max(Decimal(0), self.requested_qty - self.filled_qty)


class NextStepKind(StrEnum):
    WAIT = "wait"
    CANCEL_AND_FALLBACK = "cancel_and_fallback"
    DONE = "done"


@dataclass(frozen=True, slots=True)
class NextStepDecision:
    """Output of `decide_next_step`. The executor reads `kind` and acts."""

    kind: NextStepKind
    remaining_qty: Decimal | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if self.kind is NextStepKind.CANCEL_AND_FALLBACK and self.remaining_qty is None:
            raise ValueError("CANCEL_AND_FALLBACK decision requires remaining_qty")
        if (
            self.kind is NextStepKind.CANCEL_AND_FALLBACK
            and self.remaining_qty is not None
            and self.remaining_qty <= 0
        ):
            raise ValueError(f"CANCEL_AND_FALLBACK remaining_qty must be positive (got {self.remaining_qty})")


# Public DTO surface (re-export for executor adapters that want a single `from
# bot.application.services.maker_execution_policy import *`-style hub).
__all__ = [
    "ExecutionPlan",
    "FillEvent",
    "LegSpec",
    "LegState",
    "LegStatus",
    "MakerCapabilities",
    "MakerConfig",
    "NextStepDecision",
    "NextStepKind",
    "Quote",
    "decide_next_step",
    "hedge_sync_override",
    "plan_placement",
]


# Public decision functions


def plan_placement(
    leg: LegSpec,
    quote: Quote,
    caps: MakerCapabilities,
    config: MakerConfig,
) -> ExecutionPlan:
    """Decide how to place this leg."""
    if not config.enabled:
        return ExecutionPlan(
            order_type="market",
            limit_price=None,
            post_only=False,
            timeout_sec=0,
            fallback_strategy="none",
        )

    bps = caps.default_offset_bps
    if leg.side is Side.LONG:
        # Buying - price below ask to be on the bid side.
        raw = quote.ask * (Decimal(1) - bps / Decimal(10_000))
    else:
        # Selling - price above bid to be on the ask side.
        raw = quote.bid * (Decimal(1) + bps / Decimal(10_000))

    return ExecutionPlan(
        order_type="limit",
        limit_price=Price(raw),
        post_only=caps.post_only_supported,
        timeout_sec=caps.default_timeout_sec,
        fallback_strategy="market" if config.fallback_to_market else "none",
    )


def decide_next_step(state: LegState, config: MakerConfig) -> NextStepDecision:
    """What should the leg do *now*?"""
    if state.status in (LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.FAILED):
        return NextStepDecision(kind=NextStepKind.DONE, reason=f"status={state.status.value}")

    # Fully filled by fills aggregate (executor may not have updated status yet
    # on this tick).
    if state.remaining_qty == 0:
        return NextStepDecision(kind=NextStepKind.DONE, reason="filled_qty_reached_requested")

    if state.elapsed_sec >= state.plan.timeout_sec:
        return NextStepDecision(
            kind=NextStepKind.CANCEL_AND_FALLBACK,
            remaining_qty=state.remaining_qty,
            reason="timeout_elapsed",
        )

    return NextStepDecision(kind=NextStepKind.WAIT, reason="within_timeout")


def hedge_sync_override(
    long_state: LegState,
    short_state: LegState,
    config: MakerConfig,
) -> tuple[NextStepDecision | None, NextStepDecision | None]:
    """Cross-leg coordination: once one leg has finalised, the sibling may need its policy overridden
    to bound the naked-exposure window.
    """

    def _both_done() -> bool:
        terminal_long = long_state.status in (LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.FAILED)
        terminal_short = short_state.status in (LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.FAILED)
        return terminal_long and terminal_short

    if _both_done():
        return None, None

    def _escalate(state: LegState) -> NextStepDecision:
        return NextStepDecision(
            kind=NextStepKind.CANCEL_AND_FALLBACK,
            remaining_qty=state.remaining_qty,
            reason="hedge_sync_escalation",
        )

    def _needs_escalation_after_sibling_filled(state: LegState) -> bool:
        if state.status in (
            LegStatus.FILLED,
            LegStatus.CANCELLED,
            LegStatus.FAILED,
        ):  # pragma: no cover - _both_done() catches this before we get here
            return False
        if state.remaining_qty == 0:
            # Fills aggregate matches requested but status hasn't ticked over
            # yet - leg is effectively done, no escalation needed.
            return False
        if config.hedge_sync_strict:
            return True
        # Non-strict: give a grace window past the plan's timeout.
        grace_threshold = state.plan.timeout_sec - config.hedge_sync_extra_timeout_sec
        return state.elapsed_sec >= grace_threshold

    long_override: NextStepDecision | None = None
    short_override: NextStepDecision | None = None

    # Sibling FILLED (FAILED also implies "partner won't help - flatten").
    if long_state.status in (LegStatus.FILLED, LegStatus.FAILED) and _needs_escalation_after_sibling_filled(
        short_state
    ):
        short_override = _escalate(short_state)
    if short_state.status in (LegStatus.FILLED, LegStatus.FAILED) and _needs_escalation_after_sibling_filled(
        long_state
    ):
        long_override = _escalate(long_state)

    return long_override, short_override


# Type checkers don't see `field` as used unless explicitly referenced;
# `frozen=True, slots=True` is the project's dataclass house style and `field`
# is imported for future DTO extensions (rebate amounts etc.).
_ = field
