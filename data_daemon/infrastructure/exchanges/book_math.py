"""One definition of the order-book measurement."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


# A parsed level: (price, size), sizes in the venue's own units.
Level = tuple[float, float]


@dataclass(frozen=True, slots=True)
class BookMeasure:
    """What one book is worth, in the dataset's own conventions."""

    # The touch, or 0.0 when that side is absent or the book is crossed (the
    # parquet writer maps 0.0 to null).
    best_bid: float
    best_ask: float
    # 0.0 when the touch is not two-sided - spread unmeasured, exactly the
    # meaning a zero spread already has everywhere in the dataset.
    bid_ask_pct: float
    # 0.0 for an empty book or an empty band - measured either way; the caller
    # stamps ``depth_basis`` to say so.
    depth_usd: float
    two_sided: bool


def measure_book(
    bids: Iterable[Level],
    asks: Iterable[Level],
    *,
    band_pct: float,
    contract_size: float = 1.0,
) -> BookMeasure:
    """Measure a parsed book. Never returns None: a venue that answered is a venue that was measured,
    whatever it answered with.
    """
    valid_bids = [(p, s) for p, s in bids if p > 0 and s is not None and s > 0]
    valid_asks = [(p, s) for p, s in asks if p > 0 and s is not None and s > 0]
    bid = max((p for p, _ in valid_bids), default=0.0)
    ask = min((p for p, _ in valid_asks), default=0.0)

    if bid and ask and not ask > bid:
        # Crossed: neither touch is trustworthy.
        return BookMeasure(best_bid=0.0, best_ask=0.0, bid_ask_pct=0.0, depth_usd=0.0, two_sided=False)
    if not (bid and ask):
        return BookMeasure(best_bid=bid, best_ask=ask, bid_ask_pct=0.0, depth_usd=0.0, two_sided=False)

    mid = (bid + ask) / 2
    band = mid * band_pct / 100
    depth = sum(p * s for p, s in valid_bids if p >= mid - band)
    depth += sum(p * s for p, s in valid_asks if p <= mid + band)
    return BookMeasure(
        best_bid=bid,
        best_ask=ask,
        bid_ask_pct=(ask - bid) / mid * 100,
        depth_usd=depth * contract_size,
        two_sided=True,
    )
