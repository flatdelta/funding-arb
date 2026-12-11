"""Fixtures and builders for entity-level tests."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.domain.entities.pair_stats import PairStats
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)


FROZEN_TIME = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def make_pair(
    long_ex: str = "aster",
    short_ex: str = "binance",
    dex_side: ExchangeKind = ExchangeKind.DEX,
) -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange(long_ex),
        short_exchange=Exchange(short_ex),
        dex_side=dex_side,
    )


def make_position(
    symbol: str = "BTCUSDT",
    pair: ExchangePair | None = None,
) -> Position:
    return Position.new(symbol=Symbol(symbol), pair=pair or make_pair())


def make_long_fill(
    exchange: str = "aster",
    qty: str = "0.1",
    price: str = "60000",
) -> LegFill:
    return LegFill(
        exchange=exchange,
        side=Side.LONG,
        quantity=Quantity(Decimal(qty)),
        price=Price.of(price),
    )


def make_short_fill(
    exchange: str = "binance",
    qty: str = "-0.1",
    price: str = "60010",
) -> LegFill:
    return LegFill(
        exchange=exchange,
        side=Side.SHORT,
        quantity=Quantity(Decimal(qty)),
        price=Price.of(price),
    )


def make_pair_stats(
    symbol: str = "BTCUSDT",
    pair: ExchangePair | None = None,
    stability_3d: str = "0.8",
    avg_apr_3d: str = "2.0",
    liquidity: str = "0.9",
    spread_decay_4h: str = "0.1",
    current_spread_hourly: str | None = None,
    long_rate: FundingRate | None = None,
    short_rate: FundingRate | None = None,
    long_price: str = "60000",
    short_price: str = "60010",
) -> PairStats:
    pair = pair or make_pair()
    if long_rate is not None or short_rate is not None:
        # Explicit per-leg rates (e.g. baseline-floor gate tests).
        long_rate = long_rate if long_rate is not None else FundingRate.of_raw("0.00005", interval_hours=8)
        short_rate = short_rate if short_rate is not None else FundingRate.of_raw("0.0001", interval_hours=8)
    elif current_spread_hourly is not None:
        # Build spread with exact hourly value: long=0, short=desired
        hourly = Decimal(current_spread_hourly)
        long_rate = FundingRate.of_raw("0", interval_hours=1)
        short_rate = FundingRate(hourly, 1)
    else:
        long_rate = FundingRate.of_raw("0.00005", interval_hours=8)
        short_rate = FundingRate.of_raw("0.0001", interval_hours=8)
    spread = Spread(long_rate=long_rate, short_rate=short_rate)
    return PairStats(
        symbol=Symbol(symbol),
        pair=pair,
        current_spread=spread,
        long_price=Price.of(long_price),
        short_price=Price.of(short_price),
        avg_spread_apr_3d=AnnualRate.from_fraction(avg_apr_3d),
        avg_spread_apr_7d=AnnualRate.from_fraction("1.8"),
        stability_3d=Ratio.from_fraction(stability_3d),
        stability_7d=Ratio.from_fraction("0.75"),
        streak_hours=Decimal("24"),
        max_negative_streak_h=Decimal("2"),
        spread_decay_4h=Ratio.from_fraction(spread_decay_4h),
        total_samples=280,
        data_hours=Decimal("72"),
        entry_basis=SlippagePct.from_percent("-0.02"),
        liquidity_score=Ratio.from_fraction(liquidity),
    )


def make_entry_slippage(pct: str = "-0.02") -> SlippagePct:
    return SlippagePct.from_percent(pct)
