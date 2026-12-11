"""bot.domain.services.sizing.basis_range_size_multiplier - the single-sourced vol-adjusted sizing ramp
shared by the live tick orchestrator and the backtester simulator (hard review #4).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.services.sizing import basis_range_size_multiplier


def _m(br: str | None, start: str | None, end: str | None) -> Decimal:
    return basis_range_size_multiplier(
        basis_range=None if br is None else Decimal(br),
        start=None if start is None else Decimal(start),
        end=None if end is None else Decimal(end),
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [(None, "5"), ("2", None), ("5", "2"), ("5", "5")],  # unset start/end, end<start, end==start
)
def test_off_when_thresholds_unset_or_invalid(start: str | None, end: str | None) -> None:
    assert _m("3", start, end) == Decimal(1)


def test_full_size_when_basis_range_unavailable() -> None:
    assert _m(None, "2", "6") == Decimal(1)


def test_full_size_at_or_below_start() -> None:
    assert _m("2", "2", "6") == Decimal(1)  # == start
    assert _m("1", "2", "6") == Decimal(1)  # < start


def test_zero_at_or_above_end() -> None:
    assert _m("6", "2", "6") == Decimal(0)  # == end
    assert _m("9", "2", "6") == Decimal(0)  # > end


def test_linear_ramp_between() -> None:
    assert _m("4", "2", "6") == Decimal("0.5")  # midpoint -> (6-4)/(6-2)
    assert _m("3", "2", "6") == Decimal("0.75")  # quarter -> (6-3)/(6-2)
