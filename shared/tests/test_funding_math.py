"""The canonical 8h->APR factor, single-sourced for bot.domain + api."""

from __future__ import annotations

from decimal import Decimal

from shared.funding_math import PERIODS_8H_PER_YEAR, apr_from_rate_8h


def test_periods_8h_per_year_is_canonical() -> None:
    # 1095 = 365 days * 24h / 8h = 3 periods/day * 365 - pin all three derivations
    # so a wrong "fix" to one encoding is caught (the dup these replaced disagreed
    # only by float-vs-Decimal, but a future edit could diverge the value).
    assert PERIODS_8H_PER_YEAR == 1095
    assert PERIODS_8H_PER_YEAR == 365 * 24 // 8
    assert PERIODS_8H_PER_YEAR == 3 * 365


def test_apr_from_rate_8h() -> None:
    assert apr_from_rate_8h(Decimal("0.0001")) == Decimal("0.0001") * PERIODS_8H_PER_YEAR
    assert apr_from_rate_8h(Decimal(0)) == Decimal(0)
