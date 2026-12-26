"""Cross-venue funding spreads: which venue to be long on, which to be short on."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations


# Two venues quoting one ticker further apart than this are treated as two
# different things: another asset under the same name, another contract
# multiplier, or a price that stopped updating. When this was measured, 92 of
# 1104 symbols had such a venue, and they took the top three places of the
# unfiltered table.
MAX_PRICE_GAP = 0.05


@dataclass(frozen=True, slots=True)
class VenueRate:
    """One symbol on one venue. Rates are fractions per 8 hours."""

    exchange: str
    is_dex: bool
    rate_8h: float
    avg_rate_8h: float
    interval_hours: int
    price: float | None
    taker_fee: float | None
    timestamp: datetime


@dataclass(frozen=True, slots=True)
class QuotedRate:
    """A venue in a symbol's row. ``same_price`` is False when its price is too far from the chosen
    pair's for the two to be the same contract.
    """

    venue: VenueRate
    same_price: bool


@dataclass(frozen=True, slots=True)
class SpreadRow:
    symbol: str
    long: VenueRate
    short: VenueRate
    venues: tuple[QuotedRate, ...]

    @property
    def spread_8h(self) -> float:
        return self.short.rate_8h - self.long.rate_8h

    @property
    def avg_spread_8h(self) -> float:
        """The same two legs over the averaging window."""
        return self.short.avg_rate_8h - self.long.avg_rate_8h

    @property
    def price_gap(self) -> float | None:
        """Short price over long price, as a fraction of their mid."""
        return price_gap(self.long.price, self.short.price)

    @property
    def round_trip_fee(self) -> float | None:
        """Taker fees to open and close both legs, as a fraction of one leg."""
        if self.long.taker_fee is None or self.short.taker_fee is None:
            return None
        return 2 * (self.long.taker_fee + self.short.taker_fee)

    @property
    def hours_to_cover_fees(self) -> float | None:
        """Hours of the average spread that pay the taker fees."""
        fee = self.round_trip_fee
        if fee is None or self.avg_spread_8h <= 0:
            return None
        return fee / self.avg_spread_8h * 8


@dataclass(frozen=True, slots=True)
class SpreadsReport:
    rows: tuple[SpreadRow, ...]
    # Every venue with a current rate, whatever the filters.
    exchanges: tuple[str, ...]
    # Newest funding sample behind the rows; None before the first one.
    updated_at: datetime | None
    # How much funding history the averages cover.
    history_hours: float
    # What the engine config asks for before a first entry, when known.
    required_history_hours: float | None
    # Rates left out because the venue stopped reporting them.
    stale_rates: int
    # Symbols whose venues disagree on the price, so some pairs were skipped.
    price_mismatches: int


def price_gap(long_price: float | None, short_price: float | None) -> float | None:
    if long_price is None or short_price is None:
        return None
    return (short_price - long_price) / ((short_price + long_price) / 2)


def _same_price(a: float | None, b: float | None) -> bool:
    """Unknown prices pass: there is nothing to compare."""
    gap = price_gap(a, b)
    return gap is None or abs(gap) <= MAX_PRICE_GAP


def prices_disagree(rates: Iterable[VenueRate]) -> bool:
    """Whether some two of these venues cannot be quoting the same contract."""
    prices = [r.price for r in rates if r.price is not None]
    return bool(prices) and not _same_price(min(prices), max(prices))


def widest_spread(symbol: str, rates: Iterable[VenueRate], *, dex_to_cex_only: bool = False) -> SpreadRow | None:
    """The widest pair among venues that quote the same price, if there is one."""
    ordered = sorted(rates, key=lambda r: (r.rate_8h, r.exchange))
    pairs = [
        (low, high)
        for low, high in combinations(ordered, 2)
        if (not dex_to_cex_only or low.is_dex != high.is_dex) and _same_price(low.price, high.price)
    ]
    if not pairs:
        return None
    # A pair whose prices were both checked wins a tie with one that was not.
    long, short = max(
        pairs,
        key=lambda p: (p[1].rate_8h - p[0].rate_8h, p[0].price is not None and p[1].price is not None),
    )
    return SpreadRow(
        symbol=symbol,
        long=long,
        short=short,
        venues=tuple(
            QuotedRate(venue=r, same_price=_same_price(long.price, r.price) and _same_price(short.price, r.price))
            for r in ordered
        ),
    )
