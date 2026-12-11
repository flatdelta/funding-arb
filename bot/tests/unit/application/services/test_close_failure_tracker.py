"""Tests for CloseFailureTracker (close-stuck escalation policy)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from bot.application.services.close_failure_tracker import (
    CloseFailureTracker,
    FailureNoticeKind,
)
from bot.domain.entities.position_types import PositionId
from bot.tests.unit.application._fakes.ports import FakeClock


ANCHOR = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)


def _tracker(clock: FakeClock, *, alert_after: int = 3, remind_hours: float = 6.0) -> CloseFailureTracker:
    return CloseFailureTracker(clock=clock, alert_after_attempts=alert_after, remind_hours=remind_hours)


class TestCloseFailureTracker:
    def test_attempts_below_threshold_are_plain_notices(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=3)
        pid = PositionId.generate()

        first = tracker.record_failure(pid)
        second = tracker.record_failure(pid)

        assert (first.kind, first.attempts) == (FailureNoticeKind.ATTEMPT, 1)
        assert (second.kind, second.attempts) == (FailureNoticeKind.ATTEMPT, 2)
        assert first.first_failure_at == ANCHOR

    def test_threshold_attempt_escalates_then_goes_silent(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=3)
        pid = PositionId.generate()

        tracker.record_failure(pid)
        tracker.record_failure(pid)
        third = tracker.record_failure(pid)
        fourth = tracker.record_failure(pid)

        assert (third.kind, third.attempts) == (FailureNoticeKind.ESCALATE, 3)
        assert (fourth.kind, fourth.attempts) == (FailureNoticeKind.SILENT, 4)

    def test_reminder_fires_after_remind_window(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=1, remind_hours=6.0)
        pid = PositionId.generate()

        assert tracker.record_failure(pid).kind is FailureNoticeKind.ESCALATE
        clock.current = ANCHOR + timedelta(hours=5, minutes=59)
        assert tracker.record_failure(pid).kind is FailureNoticeKind.SILENT
        clock.current = ANCHOR + timedelta(hours=6, minutes=1)
        reminder = tracker.record_failure(pid)
        assert reminder.kind is FailureNoticeKind.REMIND
        assert reminder.first_failure_at == ANCHOR  # original stuck-start preserved
        # Reminder resets the window: the very next failure is silent again.
        clock.current = ANCHOR + timedelta(hours=6, minutes=2)
        assert tracker.record_failure(pid).kind is FailureNoticeKind.SILENT

    def test_success_before_escalation_returns_none_and_resets(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=3)
        pid = PositionId.generate()

        tracker.record_failure(pid)
        assert tracker.record_success(pid) is None
        # Counter reset: next failure starts from 1 again.
        assert tracker.record_failure(pid).attempts == 1

    def test_success_after_escalation_reports_attempts(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=2)
        pid = PositionId.generate()

        tracker.record_failure(pid)
        tracker.record_failure(pid)  # escalates
        tracker.record_failure(pid)  # silent
        assert tracker.record_success(pid) == 3

    def test_success_for_untracked_position_is_noop(self) -> None:
        tracker = _tracker(FakeClock(current=ANCHOR))
        assert tracker.record_success(PositionId.generate()) is None

    def test_forget_drops_tracking_silently(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=1)
        pid = PositionId.generate()

        tracker.record_failure(pid)  # escalated
        tracker.forget(pid)
        assert tracker.record_success(pid) is None  # nothing left to report
        assert tracker.record_failure(pid).attempts == 1  # fresh counter

    def test_positions_are_tracked_independently(self) -> None:
        clock = FakeClock(current=ANCHOR)
        tracker = _tracker(clock, alert_after=2)
        a, b = PositionId.generate(), PositionId.generate()

        tracker.record_failure(a)
        assert tracker.record_failure(b).attempts == 1
        assert tracker.record_failure(a).kind is FailureNoticeKind.ESCALATE

    def test_knob_properties(self) -> None:
        tracker = _tracker(FakeClock(current=ANCHOR), alert_after=7, remind_hours=2.5)
        assert tracker.alert_after_attempts == 7
        assert tracker.remind_hours == 2.5
