"""The exposure book: what each venue holds, what the DB believes, and the findings that fall out of
comparing the two - and the venues with each other.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class VenueLeg:
    """One position on one venue, as the venue reports it."""

    venue: str
    symbol: str
    qty: Decimal
    entry_price: Decimal | None = None
    mark_price: Decimal | None = None

    @property
    def price(self) -> Decimal | None:
        """Best available price for a notional: mark first, entry otherwise."""
        if self.mark_price is not None and self.mark_price > 0:
            return self.mark_price
        if self.entry_price is not None and self.entry_price > 0:
            return self.entry_price
        return None


@dataclass(frozen=True, slots=True)
class VenueRead:
    """The outcome of asking one venue for its positions."""

    venue: str
    legs: tuple[VenueLeg, ...] = ()
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BookLeg:
    """One leg of an OPEN position as the DB records it."""

    position_id: str
    venue: str
    symbol: str
    qty: Decimal


@dataclass(frozen=True, slots=True)
class BookRead:
    """The DB's view of open legs; ``ok=False`` when the DB did not answer."""

    legs: tuple[BookLeg, ...] = ()
    ok: bool = True
    error: str | None = None


class FindingKind(StrEnum):
    # |sum  long - sum  short| over the venues exceeds tolerance for a symbol.
    NAKED = "naked"
    # The DB holds an open leg on a venue that answered and shows nothing.
    LEG_MISSING = "leg_missing"
    # Venue and DB both have the leg, at quantities that do not match.
    QTY_MISMATCH = "qty_mismatch"
    # The venue holds a position the DB has no open leg for.
    UNTRACKED = "untracked"
    CHURN = "churn"
    # A venue did not answer this poll.
    VENUE_UNREADABLE = "venue_unreadable"
    # The DB did not answer this poll; venues were compared with each other only.
    BOOK_UNAVAILABLE = "book_unavailable"


# Findings that mean money is, or was, exposed - the ones that halt entries.
EXPOSURE_KINDS: frozenset[FindingKind] = frozenset(
    {
        FindingKind.NAKED,
        FindingKind.LEG_MISSING,
        FindingKind.QTY_MISMATCH,
        FindingKind.UNTRACKED,
        FindingKind.CHURN,
    }
)

# Findings that mean the guardian itself cannot see.
BLIND_KINDS: frozenset[FindingKind] = frozenset({FindingKind.VENUE_UNREADABLE, FindingKind.BOOK_UNAVAILABLE})


@dataclass(frozen=True, slots=True)
class Finding:
    kind: FindingKind
    detail: str
    symbol: str | None = None
    venue: str | None = None
    expected: Decimal | None = None
    actual: Decimal | None = None
    notional_usd: Decimal | None = None

    @property
    def key(self) -> str:
        """Identity across polls: the same (kind, venue, symbol) is the same finding."""
        return f"{self.kind.value}:{self.venue or '*'}:{self.symbol or '*'}"

    @property
    def is_exposure(self) -> bool:
        return self.kind in EXPOSURE_KINDS

    @property
    def is_blind(self) -> bool:
        return self.kind in BLIND_KINDS


@dataclass(frozen=True, slots=True)
class Tolerance:
    """How far two quantities may differ before they are two different facts."""

    rel: Decimal = Decimal("0.02")
    abs_usd: Decimal = Decimal("5")

    def __post_init__(self) -> None:
        if self.rel < 0 or self.abs_usd < 0:
            raise ValueError("tolerances must be non-negative")

    def quantities_match(self, expected: Decimal, actual: Decimal, price: Decimal | None) -> bool:
        diff = abs(expected - actual)
        if diff == 0:
            return True
        scale = max(abs(expected), abs(actual))
        if diff <= self.rel * scale:
            return True
        return price is not None and diff * price <= self.abs_usd

    def is_naked(self, net: Decimal, gross: Decimal, price: Decimal | None) -> bool:
        """``net`` = sum  signed qty, ``gross`` = sum  |qty| over the venues."""
        excess = abs(net)
        if excess == 0 or excess <= self.rel * gross:
            return False
        return price is None or excess * price > self.abs_usd


def _notional(qty: Decimal, price: Decimal | None) -> Decimal | None:
    return None if price is None else abs(qty) * price


def _aggregate_venue_legs(
    reads: Iterable[VenueRead],
) -> tuple[dict[tuple[str, str], Decimal], dict[tuple[str, str], Decimal]]:
    """Net quantity and best price per (venue, symbol) over venues that answered."""
    qty: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    price: dict[tuple[str, str], Decimal] = {}
    for read in reads:
        if not read.ok:
            continue
        for leg in read.legs:
            key = (leg.venue, leg.symbol)
            qty[key] += leg.qty
            if leg.price is not None:
                price[key] = leg.price
    return {k: v for k, v in qty.items() if v != 0}, price


def _aggregate_book_legs(book: BookRead) -> dict[tuple[str, str], Decimal]:
    qty: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for leg in book.legs:
        qty[(leg.venue, leg.symbol)] += leg.qty
    return {k: v for k, v in qty.items() if v != 0}


def diff_exposure(reads: Sequence[VenueRead], book: BookRead, tolerance: Tolerance) -> list[Finding]:
    """Compare venues against the DB and against each other."""
    findings: list[Finding] = []
    ok_venues = {r.venue for r in reads if r.ok}

    findings.extend(
        Finding(
            kind=FindingKind.VENUE_UNREADABLE,
            venue=read.venue,
            detail=f"{read.venue} did not answer: {read.error or 'unknown error'}",
        )
        for read in reads
        if not read.ok
    )

    actual, prices = _aggregate_venue_legs(reads)

    if book.ok:
        expected = _aggregate_book_legs(book)
        for (venue, symbol), exp in sorted(expected.items()):
            if venue not in ok_venues:
                # Unread or unmonitored venue: unverifiable this poll, and the
                # VENUE_UNREADABLE finding above already says why.
                continue
            act = actual.get((venue, symbol))
            price = prices.get((venue, symbol))
            if act is None:
                findings.append(
                    Finding(
                        kind=FindingKind.LEG_MISSING,
                        venue=venue,
                        symbol=symbol,
                        expected=exp,
                        actual=Decimal(0),
                        detail=f"DB holds {exp:+f} {symbol} on {venue}, the venue shows nothing",
                    )
                )
            elif not tolerance.quantities_match(exp, act, price):
                findings.append(
                    Finding(
                        kind=FindingKind.QTY_MISMATCH,
                        venue=venue,
                        symbol=symbol,
                        expected=exp,
                        actual=act,
                        notional_usd=_notional(act - exp, price),
                        detail=f"DB holds {exp:+f} {symbol} on {venue}, the venue holds {act:+f}",
                    )
                )
        for (venue, symbol), act in sorted(actual.items()):
            if (venue, symbol) not in expected:
                findings.append(
                    Finding(
                        kind=FindingKind.UNTRACKED,
                        venue=venue,
                        symbol=symbol,
                        expected=Decimal(0),
                        actual=act,
                        notional_usd=_notional(act, prices.get((venue, symbol))),
                        detail=f"{venue} holds {act:+f} {symbol}, the DB has no open leg there",
                    )
                )
    else:
        findings.append(
            Finding(
                kind=FindingKind.BOOK_UNAVAILABLE,
                detail=f"DB did not answer: {book.error or 'unknown error'}; venues compared with each other only",
            )
        )

    findings.extend(_naked_findings(reads, book, actual, prices, tolerance))
    return findings


def _naked_findings(
    reads: Sequence[VenueRead],
    book: BookRead,
    actual: dict[tuple[str, str], Decimal],
    prices: dict[tuple[str, str], Decimal],
    tolerance: Tolerance,
) -> list[Finding]:
    ok_venues = {r.venue for r in reads if r.ok}
    all_ok = all(r.ok for r in reads)
    # Symbols whose hedge may live on a venue we could not read this poll.
    unjudgeable: set[str] = set()
    if book.ok:
        unjudgeable = {leg.symbol for leg in book.legs if leg.venue not in ok_venues}
    elif not all_ok:
        # No DB to say where the hedge is and at least one venue is dark:
        # nothing can be judged naked; the blindness findings carry the alarm.
        return []

    per_symbol: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    price_of: dict[str, Decimal] = {}
    for (venue, symbol), qty in actual.items():
        per_symbol[symbol].append((venue, qty))
        price = prices.get((venue, symbol))
        if price is not None:
            price_of[symbol] = max(price_of.get(symbol, Decimal(0)), price)

    out: list[Finding] = []
    for symbol in sorted(per_symbol):
        if symbol in unjudgeable:
            continue
        legs = per_symbol[symbol]
        net = sum((q for _, q in legs), Decimal(0))
        gross = sum((abs(q) for _, q in legs), Decimal(0))
        price = price_of.get(symbol)
        if tolerance.is_naked(net, gross, price):
            venues = ", ".join(f"{v} {q:+f}" for v, q in sorted(legs))
            out.append(
                Finding(
                    kind=FindingKind.NAKED,
                    symbol=symbol,
                    actual=net,
                    notional_usd=_notional(net, price),
                    detail=f"net {net:+f} {symbol} across venues ({venues})",
                )
            )
    return out
