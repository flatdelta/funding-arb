"""Operator-facing text for Telegram. Pure formatting, kept out of the use case."""

from __future__ import annotations

from decimal import Decimal

from guardian.domain.escalation import Event, Transition
from guardian.domain.exposure import Finding, FindingKind
from guardian.domain.flatten import FlattenOrder


_SEVERITY_BY_KIND: dict[FindingKind, str] = {
    FindingKind.NAKED: "error",
    FindingKind.LEG_MISSING: "error",
    FindingKind.QTY_MISMATCH: "error",
    FindingKind.UNTRACKED: "warning",
    FindingKind.CHURN: "warning",
    FindingKind.VENUE_UNREADABLE: "warning",
    FindingKind.BOOK_UNAVAILABLE: "warning",
}


def _usd(value: Decimal | None) -> str:
    return "" if value is None else f" (≈ ${value:,.2f})"


def severity_for(event: Event) -> str:
    if event.transition is Transition.CLEARED:
        return "info"
    if event.transition is Transition.NEW:
        # First sighting of a blind finding is noise until confirmed.
        return "warning" if event.finding.is_blind else _SEVERITY_BY_KIND[event.finding.kind]
    return "error" if event.finding.is_exposure else _SEVERITY_BY_KIND[event.finding.kind]


def format_event(event: Event) -> str:
    f: Finding = event.finding
    head = {
        Transition.NEW: "GUARDIAN",
        Transition.CONFIRMED: f"GUARDIAN CONFIRMED x{event.count}",
        Transition.REMINDER: f"GUARDIAN still open x{event.count}",
        Transition.CLEARED: f"GUARDIAN cleared after {event.count} poll(s)",
    }[event.transition]
    where = " ".join(part for part in (f.venue, f.symbol) if part)
    return f"{head} - {f.kind.value.upper()} {where}\n{f.detail}{_usd(f.notional_usd)}".rstrip()


def format_halt(reason: str) -> str:
    return f"GUARDIAN halted entries\n{reason}"


def format_release() -> str:
    return "GUARDIAN released its halt - no open findings"


def format_flatten(order: FlattenOrder, outcome: str) -> str:
    return (
        f"GUARDIAN flatten {order.side.upper()} {order.qty:f} {order.symbol} on {order.venue}"
        f"{_usd(order.notional_usd)}\n{order.reason}\n-> {outcome}"
    )
