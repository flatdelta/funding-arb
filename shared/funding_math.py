"""Canonical funding-rate math shared across bounded contexts."""

from __future__ import annotations

from decimal import Decimal
from typing import Final


# Number of 8-hour funding periods in a year (``365 * 24 / 8`` == ``3 * 365``),
# the multiplier that turns an 8h-equivalent rate into an APR.
PERIODS_8H_PER_YEAR: Final[int] = 1095


def apr_from_rate_8h(rate_8h: Decimal) -> Decimal:
    """Annualize an 8h-equivalent funding rate (Decimal domain path)."""
    return rate_8h * PERIODS_8H_PER_YEAR
