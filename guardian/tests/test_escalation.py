"""Consecutive confirmations: one sighting is a warning, N in a row is a fact."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from guardian.domain.escalation import Escalator, Transition
from guardian.domain.exposure import Finding, FindingKind


T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _f(symbol: str = "X", detail: str = "d", kind: FindingKind = FindingKind.NAKED) -> Finding:
    return Finding(kind=kind, symbol=symbol, detail=detail)


def test_new_then_confirmed_then_cleared() -> None:
    esc = Escalator(escalate_after=3, remind_every=0)
    assert [e.transition for e in esc.observe([_f()], T0)] == [Transition.NEW]
    assert esc.observe([_f()], T0 + timedelta(minutes=1)) == []
    events = esc.observe([_f(detail="moved")], T0 + timedelta(minutes=2))
    assert [(e.transition, e.count) for e in events] == [(Transition.CONFIRMED, 3)]
    assert events[0].finding.detail == "moved"  # latest detail wins
    assert events[0].first_seen == T0
    assert esc.count("naked:*:X") == 3
    cleared = esc.observe([], T0 + timedelta(minutes=3))
    assert [(e.transition, e.count) for e in cleared] == [(Transition.CLEARED, 3)]
    assert esc.count("naked:*:X") == 0
    assert esc.open() == []


def test_reminders_every_n_polls_after_confirmation() -> None:
    esc = Escalator(escalate_after=2, remind_every=3)
    seen = []
    for i in range(9):
        seen.extend((e.transition, e.count) for e in esc.observe([_f()], T0 + timedelta(minutes=i)))
    assert seen == [(Transition.NEW, 1), (Transition.CONFIRMED, 2), (Transition.REMINDER, 5), (Transition.REMINDER, 8)]


def test_escalate_after_one_confirms_immediately_on_second_poll() -> None:
    esc = Escalator(escalate_after=1, remind_every=0)
    assert [e.transition for e in esc.observe([_f()], T0)] == [Transition.NEW]
    assert esc.observe([_f()], T0) == []  # count 2 != escalate_after, reminders off


def test_duplicate_keys_in_one_poll_count_once() -> None:
    esc = Escalator()
    events = esc.observe([_f(detail="a"), _f(detail="b")], T0)
    assert len(events) == 1 and events[0].finding.detail == "a"


def test_at_least_filters_by_count() -> None:
    esc = Escalator()
    esc.observe([_f("A"), _f("B")], T0)
    esc.observe([_f("A")], T0)
    assert [s.finding.symbol for s in esc.at_least(2)] == ["A"]
    assert esc.escalate_after == 3


def test_invalid_parameters() -> None:
    with pytest.raises(ValueError):
        Escalator(escalate_after=0)
    with pytest.raises(ValueError):
        Escalator(remind_every=-1)
