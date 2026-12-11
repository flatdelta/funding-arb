"""Liquidity entry gate for the backtester."""

from __future__ import annotations

from shared.market_data_schema import depth_measured


# (oi_usd, depth_usd, bid_ask_pct[, depth_basis]) - bid_ask_pct is in PERCENT
# units ((ask-bid)/mid*100), matching the data_daemon writer.
#
# depth_basis is optional because history is: the liquidity dataset predates
# that column by months, and a window without it behaves exactly as this gate
# always did.
LiquiditySnapshot = tuple[float, float, float] | tuple[float, float, float, str]


def _depth_basis(snapshot: LiquiditySnapshot) -> str:
    """The basis if this window carried one, "" for an untagged window."""
    return snapshot[3] if len(snapshot) == 4 else ""


def passes_liquidity(
    *,
    long_snapshot: LiquiditySnapshot | None,
    short_snapshot: LiquiditySnapshot | None,
    position_usd: float,
    min_oi_multiple: float,
    min_depth_ratio: float,
    max_bid_ask_pct: float,
    long_spread_hard_cap: float,
    short_spread_hard_cap: float,
    dataset_available: bool,
    refuse_unmeasured: bool = False,
) -> bool:
    """True if the pair clears the liquidity gate."""
    if not dataset_available:
        return True
    if long_snapshot is None or short_snapshot is None:
        return False
    if position_usd <= 0:
        return True

    long_oi, long_depth, long_spread = long_snapshot[:3]
    short_oi, short_depth, short_spread = short_snapshot[:3]
    # Not a re-derivation: the same shared predicate the production checker
    # branches on. The parity test now pins the call sites, not two copies of
    # the rule.
    long_depth_measured = depth_measured(long_depth, _depth_basis(long_snapshot))
    short_depth_measured = depth_measured(short_depth, _depth_basis(short_snapshot))

    # A field the venue never reported reads as 0.0 and walks through every
    # comparison below untouched. Name those before deciding, so a pass has to
    # admit what it did not look at.
    unmeasured = False
    if min_oi_multiple > 0 and (long_oi <= 0 or short_oi <= 0):
        unmeasured = True
    if min_depth_ratio > 0 and (not long_depth_measured or not short_depth_measured):
        unmeasured = True
    if (max_bid_ask_pct > 0 or long_spread_hard_cap > 0) and long_spread <= 0:
        unmeasured = True
    if (max_bid_ask_pct > 0 or short_spread_hard_cap > 0) and short_spread <= 0:
        unmeasured = True
    if unmeasured and refuse_unmeasured:
        return False

    min_oi = position_usd * min_oi_multiple
    if long_oi > 0 and long_oi < min_oi:
        return False
    if short_oi > 0 and short_oi < min_oi:
        return False

    if min_depth_ratio > 0:
        if long_depth_measured and long_depth / position_usd < min_depth_ratio:
            return False
        if short_depth_measured and short_depth / position_usd < min_depth_ratio:
            return False

    # Hard caps first (dead-orderbook floor), then the soft per-leg limit (=
    # max_bid_ask_pct; the production per-leg overrides are unset in the live
    # config so both legs share the one cap).
    if long_spread_hard_cap > 0 and long_spread > long_spread_hard_cap:
        return False
    if short_spread_hard_cap > 0 and short_spread > short_spread_hard_cap:
        return False
    if max_bid_ask_pct > 0 and long_spread > max_bid_ask_pct:
        return False
    return not (max_bid_ask_pct > 0 and short_spread > max_bid_ask_pct)
