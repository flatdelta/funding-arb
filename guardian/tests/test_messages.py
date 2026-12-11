from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from guardian.application import messages
from guardian.domain.escalation import Event, Transition
from guardian.domain.exposure import Finding, FindingKind
from guardian.domain.flatten import FlattenOrder


T0 = datetime(2026, 9, 8, tzinfo=UTC)


def _event(transition: Transition, kind: FindingKind = FindingKind.NAKED, count: int = 1) -> Event:
    f = Finding(
        kind=kind,
        symbol="X",
        venue="aster" if kind is not FindingKind.NAKED else None,
        detail="detail",
        notional_usd=Decimal("995.24"),
    )
    return Event(transition, f, count, T0)


def test_severity_ladder() -> None:
    assert messages.severity_for(_event(Transition.NEW)) == "error"
    assert messages.severity_for(_event(Transition.NEW, FindingKind.UNTRACKED)) == "warning"
    assert messages.severity_for(_event(Transition.NEW, FindingKind.VENUE_UNREADABLE)) == "warning"
    assert messages.severity_for(_event(Transition.CONFIRMED, FindingKind.UNTRACKED, 3)) == "error"
    assert messages.severity_for(_event(Transition.CONFIRMED, FindingKind.BOOK_UNAVAILABLE, 3)) == "warning"
    assert messages.severity_for(_event(Transition.CLEARED, count=4)) == "info"


def test_format_event_variants() -> None:
    assert messages.format_event(_event(Transition.NEW)).startswith("GUARDIAN - NAKED X\ndetail (≈ $995.24)")
    assert "CONFIRMED x3" in messages.format_event(_event(Transition.CONFIRMED, FindingKind.LEG_MISSING, 3))
    assert "still open x33" in messages.format_event(_event(Transition.REMINDER, count=33))
    assert "cleared after 4 poll(s)" in messages.format_event(_event(Transition.CLEARED, count=4))
    assert "LEG_MISSING aster X" in messages.format_event(_event(Transition.NEW, FindingKind.LEG_MISSING))


def test_halt_release_and_flatten_texts() -> None:
    assert messages.format_halt("naked X").startswith("GUARDIAN halted entries\nnaked X")
    assert "released" in messages.format_release()
    order = FlattenOrder(
        venue="aster", symbol="X", side="buy", qty=Decimal("27065"), notional_usd=Decimal("811.95"), reason="why"
    )
    text = messages.format_flatten(order, "filled, filled 27065")
    assert text.startswith("GUARDIAN flatten BUY 27065 X on aster (≈ $811.95)\nwhy\n-> filled")
    no_px = FlattenOrder(venue="a", symbol="X", side="sell", qty=Decimal(1), notional_usd=None, reason="r")
    assert "(≈" not in messages.format_flatten(no_px, "rejected")
