"""PairStatsQueryService - builds PairStats snapshots from live data."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from bot.application.dto.market_quote import MarketQuote
from bot.domain.entities.pair_stats import PairStats
from bot.domain.services.rate_persistence import RateStatistics
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import Ratio, SlippagePct
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import ExchangePair, Symbol


def assemble_pair_stats(
    *,
    symbol: Symbol,
    pair: ExchangePair,
    rate_stats: RateStatistics,
    long_quote: MarketQuote,
    short_quote: MarketQuote,
    liquidity_score: Ratio,
    long_latest_rate: FundingRate,
    short_latest_rate: FundingRate,
    pessimistic_basis: bool = False,
    long_half_spread_bps: Decimal = Decimal(0),
    short_half_spread_bps: Decimal = Decimal(0),
    bps_factor: Decimal = Decimal(1),
    long_book_bps: Decimal | None = None,
    short_book_bps: Decimal | None = None,
) -> PairStats:
    """Combine all inputs into a PairStats. Pure - no I/O."""
    spread = Spread(
        long_rate=long_latest_rate,
        short_rate=short_latest_rate,
    )

    long_bps = long_book_bps if long_book_bps is not None else long_half_spread_bps * bps_factor
    short_bps = short_book_bps if short_book_bps is not None else short_half_spread_bps * bps_factor

    long_mid = long_quote.mid.value
    short_mid = short_quote.mid.value
    mid = (long_mid + short_mid) / Decimal(2)
    if pessimistic_basis and mid > 0:
        long_hs = long_bps / Decimal(10000)
        short_hs = short_bps / Decimal(10000)
        long_ask = long_mid * (Decimal(1) + long_hs)
        short_bid = short_mid * (Decimal(1) - short_hs)
        basis_fraction = (short_bid - long_ask) / mid
    else:
        basis_fraction = (short_mid - long_mid) / mid if mid > 0 else Decimal(0)
    clipped = max(Decimal("-0.05"), min(Decimal("0.05"), basis_fraction))
    entry_basis = SlippagePct(clipped)

    return PairStats(
        symbol=symbol,
        pair=pair,
        current_spread=spread,
        long_price=long_quote.mid,
        short_price=short_quote.mid,
        avg_spread_apr_3d=rate_stats.avg_spread_apr_3d,
        avg_spread_apr_7d=rate_stats.avg_spread_apr_7d,
        stability_3d=rate_stats.stability_3d,
        stability_7d=rate_stats.stability_7d,
        streak_hours=rate_stats.streak_hours,
        max_negative_streak_h=rate_stats.max_negative_streak_h,
        spread_decay_4h=rate_stats.spread_decay_4h,
        total_samples=rate_stats.total_samples,
        data_hours=rate_stats.data_hours,
        entry_basis=entry_basis,
        liquidity_score=liquidity_score,
        long_crossing_bps=long_bps,
        short_crossing_bps=short_bps,
    )


def latest_rate(series: Any) -> FundingRate:
    """Return the latest FundingRate in the series, or a zero rate if empty."""
    if series.is_empty:
        return FundingRate.zero(8)
    result: FundingRate = series.samples[-1].rate
    return result
