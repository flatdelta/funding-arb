"""Funding-interval cadence derivation from settled-funding timestamps."""

from __future__ import annotations

from collections.abc import Iterable


# Funding intervals any venue actually uses, in hours.
VALID_INTERVALS: tuple[int, ...] = (1, 2, 4, 8, 24)
# A gap counts as interval `v` only if it's within this fraction of `v`.
SNAP_TOLERANCE = 0.25
# A new interval is registered only after it persists this many clean gaps.
DEBOUNCE_K = 3
# Below this many settlements there isn't enough signal - don't guess.
MIN_SETTLEMENTS = 6


def snap_gap(gap_hours: float) -> int | None:
    """Snap an inter-settlement gap to the nearest valid interval within tolerance, or None if too
    irregular to attribute to one interval (e.g. a missing-settlement 2x gap, or a 3h/6h oddity).
    """
    if gap_hours <= 0:
        return None
    best = min(VALID_INTERVALS, key=lambda v: abs(v - gap_hours))
    return best if abs(best - gap_hours) / best <= SNAP_TOLERANCE else None


def derive_interval_timeline(timestamps_ms: Iterable[int]) -> list[tuple[int, int]]:
    """Change-point timeline ``[(start_ms, interval_hours), ...]`` from settlement timestamps: interval
    is iv0 in ``[t0, t1)``, iv1 in ``[t1, t2)`` ... Empty when there isn't enough clean signal.
    """
    ts = sorted({int(t) for t in timestamps_ms})
    if len(ts) < MIN_SETTLEMENTS:
        return []
    gaps = [(ts[i + 1] - ts[i]) / 3_600_000 for i in range(len(ts) - 1)]
    snapped = [snap_gap(g) for g in gaps]

    timeline: list[tuple[int, int]] = []
    cur: int | None = None
    run_val: int | None = None
    run_len = 0
    for i, iv in enumerate(snapped):
        if iv is None:
            continue
        run_len = run_len + 1 if iv == run_val else 1
        run_val = iv
        if run_len >= DEBOUNCE_K and iv != cur:
            start = ts[0] if not timeline else ts[i - run_len + 1]
            timeline.append((start, iv))
            cur = iv
    return timeline


def current_interval(timestamps_ms: Iterable[int]) -> int | None:
    """The interval the symbol is settling on RIGHT NOW (the last debounced run), or None when there
    isn't enough clean signal - callers should then keep whatever value they already have rather
    than guess.
    """
    tl = derive_interval_timeline(timestamps_ms)
    return tl[-1][1] if tl else None


def stable_interval(*timestamp_series: Iterable[int]) -> int | None:
    """The current interval that all the given independent settlement series agree on, or None if any
    series has too little signal or they disagree.
    """
    series = list(timestamp_series)
    if len(series) < 2:
        return None
    ivs = [current_interval(ts) for ts in series]
    first = ivs[0]
    if first is None or any(iv != first for iv in ivs[1:]):
        return None
    return first
