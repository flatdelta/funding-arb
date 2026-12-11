"""Tests for shared.funding_cadence - settlement-spacing interval derivation."""

from __future__ import annotations

from shared.funding_cadence import (
    MIN_SETTLEMENTS,
    current_interval,
    derive_interval_timeline,
    snap_gap,
    stable_interval,
)


H = 3_600_000  # ms per hour


def _series(*interval_runs: tuple[int, int], start: int = 0) -> list[int]:
    """Build settlement timestamps from (interval_hours, count) runs."""
    ts = [start]
    for iv, n in interval_runs:
        for _ in range(n):
            ts.append(ts[-1] + iv * H)
    return ts


class TestSnapGap:
    def test_exact_intervals_snap(self) -> None:
        assert snap_gap(1) == 1
        assert snap_gap(4) == 4
        assert snap_gap(8) == 8

    def test_within_tolerance_snaps(self) -> None:
        assert snap_gap(1.1) == 1  # +10% of 1h
        assert snap_gap(7.5) == 8  # within 25% of 8h

    def test_irregular_gap_is_none(self) -> None:
        assert snap_gap(3) is None  # 3h is not valid and >25% from 2 or 4
        assert snap_gap(6) is None  # missing-settlement-ish, between 4 and 8
        assert snap_gap(16) is None  # 2x missing of 8h

    def test_nonpositive_is_none(self) -> None:
        assert snap_gap(0) is None
        assert snap_gap(-4) is None


class TestCurrentInterval:
    def test_steady_4h(self) -> None:
        assert current_interval(_series((4, 20))) == 4

    def test_steady_8h(self) -> None:
        assert current_interval(_series((8, 20))) == 8

    def test_hourly(self) -> None:
        assert current_interval(_series((1, 20))) == 1

    def test_switch_returns_latest(self) -> None:
        # 8h for a while, then switches to 1h (LAB-style) -> current is 1h
        assert current_interval(_series((8, 10), (1, 10))) == 1

    def test_too_few_settlements_returns_none(self) -> None:
        assert current_interval(_series((4, MIN_SETTLEMENTS - 2))) is None

    def test_single_missing_settlement_does_not_flip(self) -> None:
        # long steady 4h run with one missed settlement (a lone 8h gap) stays 4h:
        # the blip is a single gap (run_len 1 < DEBOUNCE_K) so it never registers
        # a change, and the 4h run on either side keeps the answer at 4.
        ts = _series((4, 14))
        ts = ts[:7] + ts[8:]  # drop one mid-run -> one 8h gap among many 4h gaps
        assert current_interval(ts) == 4

    def test_short_series_with_missing_settlement_is_none_not_wrong(self) -> None:
        # too short to debounce past the blip -> None (safe: caller keeps value),
        # never a confidently-wrong answer
        ts = _series((4, 6))
        ts = ts[:3] + ts[4:]
        assert current_interval(ts) is None

    def test_empty_returns_none(self) -> None:
        assert current_interval([]) is None


class TestTimeline:
    def test_single_epoch(self) -> None:
        tl = derive_interval_timeline(_series((4, 20)))
        assert [iv for _, iv in tl] == [4]

    def test_change_point_recorded(self) -> None:
        tl = derive_interval_timeline(_series((4, 10), (1, 10)))
        assert [iv for _, iv in tl] == [4, 1]
        assert tl[0][0] < tl[1][0]  # second epoch starts later

    def test_dedupes_and_sorts_unordered_input(self) -> None:
        base = _series((8, 20))
        shuffled = [*reversed(base), base[5]]  # reversed + a duplicate
        assert [iv for _, iv in derive_interval_timeline(shuffled)] == [8]

    def test_irregular_gap_is_skipped_not_a_change(self) -> None:
        # a lone un-snappable 3h gap inside a steady 4h run is ignored (inherits
        # the prevailing interval) rather than registering a phantom epoch.
        ts = [0]
        for g in (4, 4, 4, 3, 4, 4, 4):  # one 3h gap among 4h
            ts.append(ts[-1] + g * H)
        assert [iv for _, iv in derive_interval_timeline(ts)] == [4]


class TestStableInterval:
    def test_two_series_agree(self) -> None:
        assert stable_interval(_series((8, 20)), _series((8, 12))) == 8

    def test_three_series_agree(self) -> None:
        assert stable_interval(_series((4, 20)), _series((4, 12)), _series((4, 30))) == 4

    def test_disagreement_is_none(self) -> None:
        # the glitch case: one path returns phantom 4h, the other clean 8h
        assert stable_interval(_series((4, 20)), _series((8, 20))) is None

    def test_any_insufficient_series_is_none(self) -> None:
        # plain path agrees on 8h but the other has too little signal -> don't guess
        assert stable_interval(_series((8, 20)), _series((8, MIN_SETTLEMENTS - 2))) is None

    def test_first_series_insufficient_is_none(self) -> None:
        # the first series is the short one (covers the `first is None` branch)
        assert stable_interval(_series((8, MIN_SETTLEMENTS - 2)), _series((8, 20))) is None

    def test_single_series_is_none(self) -> None:
        # cross-validation needs at least two independent series
        assert stable_interval(_series((8, 20))) is None

    def test_no_series_is_none(self) -> None:
        assert stable_interval() is None


class TestChangePointDirection:
    """The reported change point is exact or LATE - never early."""

    @staticmethod
    def _reported_vs_true(pre: list[float], post: list[float]) -> tuple[int, int] | None:
        """Build a series from gap sequences and return (reported, true) starts."""
        ts, t = [0], 0
        for gap in pre + post:
            t += int(gap * H)
            ts.append(t)
        true_start = ts[len(pre)]  # left end of the first gap at the new spacing
        timeline = derive_interval_timeline(ts)
        if len(timeline) < 2:
            return None
        return timeline[-1][0], true_start

    def test_clean_transition_is_exact(self) -> None:
        got = self._reported_vs_true([8] * 5, [1] * 8)
        assert got is not None
        reported, true_start = got
        assert reported == true_start

    def test_skipped_gap_inside_the_new_run_reports_late(self) -> None:
        # 3h is un-snappable (ties resolve to 2, and 3 is >25% from it), so it is
        # `continue`d: i advances, run_len does not, and the start drifts forward.
        got = self._reported_vs_true([8] * 5, [1, 1, 3, 1, 1, 1, 1])
        assert got is not None
        reported, true_start = got
        assert reported > true_start

    def test_never_reports_an_early_start(self) -> None:
        unsnappable = [12, 16, 0.5, 0.3]
        for old, new in ((8, 1), (1, 8), (4, 2), (2, 4), (8, 4), (1, 4)):
            for n_odd in range(4):
                for pos in range(1, 6):
                    post: list[float] = [new] * 9
                    for k in range(n_odd):
                        post.insert(min(pos + k, len(post)), unsnappable[k % len(unsnappable)])
                    got = self._reported_vs_true([old] * 5, post)
                    if got is None:
                        continue
                    reported, true_start = got
                    assert reported >= true_start, f"early start: {old}h->{new}h odd={n_odd} pos={pos}"
