"""What crossing one leg's book costs, estimated at scan time."""

from __future__ import annotations

from decimal import Decimal


# Median-restoring calibration of the raw book formula (174 live fills).
BOOK_IMPACT_FACTOR = Decimal("1.17")

STATIC = "static"
BOOK_IMPACT = "book_impact"
SCORING_COST_MODELS = (STATIC, BOOK_IMPACT)


def book_impact_bps(
    *,
    bid_ask_pct: Decimal,
    depth_usd: Decimal,
    notional_usd: Decimal,
    factor: Decimal = BOOK_IMPACT_FACTOR,
) -> Decimal | None:
    """Taker cost of `notional_usd` against one measured book, in bps."""
    if bid_ask_pct <= 0 or depth_usd <= 0:
        return None
    half_spread_bps = bid_ask_pct * Decimal(50)
    impact_bps = Decimal(100) * notional_usd / depth_usd
    return (half_spread_bps + impact_bps) * factor
