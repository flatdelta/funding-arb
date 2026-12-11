"""Flatten planning and its governor."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from guardian.domain.exposure import VenueLeg, VenueRead
from guardian.domain.flatten import FlattenGovernor, FlattenOrder, plan_flatten


NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _leg(venue: str, qty: str, price: str | None = "0.03") -> VenueLeg:
    return VenueLeg(venue=venue, symbol="X", qty=Decimal(qty), mark_price=None if price is None else Decimal(price))


def test_reduces_the_biggest_same_sign_leg_clamped_to_its_size() -> None:
    reads = [VenueRead("a", (_leg("a", "-27065"),)), VenueRead("b", (_leg("b", "-10"),))]
    decision = plan_flatten(symbol="X", net=Decimal("-27075"), reads=reads, max_notional_usd=Decimal("2000"))
    order = decision.order
    assert order is not None
    assert (order.venue, order.side, order.qty) == ("a", "buy", Decimal("27065"))
    assert order.notional_usd == Decimal("811.95")
    assert "a holds -27065" in order.reason


def test_partial_excess_sells_only_the_excess() -> None:
    reads = [VenueRead("a", (_leg("a", "100"),)), VenueRead("b", (_leg("b", "-40"),))]
    order = plan_flatten(symbol="X", net=Decimal("60"), reads=reads, max_notional_usd=Decimal("2000")).order
    assert order is not None
    assert (order.venue, order.side, order.qty) == ("a", "sell", Decimal("60"))


def test_refuses_over_the_cap_and_without_a_holder() -> None:
    reads = [VenueRead("a", (_leg("a", "100000"),))]
    refused = plan_flatten(symbol="X", net=Decimal("100000"), reads=reads, max_notional_usd=Decimal("1500"))
    assert refused.order is None and "cap is $1500.00" in refused.reason
    none = plan_flatten(symbol="X", net=Decimal("-5"), reads=reads, max_notional_usd=Decimal("1500"))
    assert none.order is None and "no venue holds the short side" in none.reason
    assert plan_flatten(symbol="X", net=Decimal(0), reads=reads, max_notional_usd=Decimal(1)).order is None


def test_unread_venues_and_other_symbols_are_ignored_and_no_price_means_no_cap() -> None:
    reads = [
        VenueRead("dark", (_leg("dark", "100"),), ok=False),
        VenueRead("a", (VenueLeg("a", "Y", Decimal("100")), _leg("a", "10", None))),
    ]
    order = plan_flatten(symbol="X", net=Decimal("10"), reads=reads, max_notional_usd=Decimal("0.01")).order
    assert order is not None and order.venue == "a" and order.notional_usd is None


def _order(venue: str = "a", symbol: str = "X") -> FlattenOrder:
    return FlattenOrder(venue=venue, symbol=symbol, side="sell", qty=Decimal(1), notional_usd=None, reason="r")


def test_governor_cooldown_and_hourly_cap() -> None:
    gov = FlattenGovernor(cooldown=timedelta(minutes=5), max_per_symbol_per_hour=2)
    assert gov.refusal(_order(), NOW) is None
    gov.record(_order(), NOW)
    assert "cooldown" in (gov.refusal(_order(), NOW + timedelta(minutes=1)) or "")
    # A different venue, same symbol: no cooldown, cap not yet reached.
    assert gov.refusal(_order("b"), NOW + timedelta(minutes=1)) is None
    gov.record(_order("b"), NOW + timedelta(minutes=1))
    assert "cap: 2 flatten actions" in (gov.refusal(_order("c"), NOW + timedelta(minutes=2)) or "")
    # An hour later the cap window has rolled over.
    assert gov.refusal(_order("c"), NOW + timedelta(minutes=62)) is None
