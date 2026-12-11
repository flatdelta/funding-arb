"""Unit spec for the shared capital value objects."""

from __future__ import annotations

from decimal import Decimal

from treasury.domain.capital import CapitalSnapshot, VenueCapital


def test_reservable_nets_margin_and_buffer() -> None:
    v = VenueCapital(venue="lighter", total=Decimal("300"), in_margin=Decimal("100"), protected_buffer=Decimal("50"))
    assert v.reservable == Decimal("150")


def test_reservable_never_negative() -> None:
    # margin + buffer exceed total -> clamps at zero, not a negative loan capacity
    v = VenueCapital(venue="aster", total=Decimal("100"), in_margin=Decimal("80"), protected_buffer=Decimal("40"))
    assert v.reservable == Decimal("0")


def test_snapshot_venue_lookup_found_and_missing() -> None:
    snap = CapitalSnapshot(
        total_capital=Decimal("1000"),
        venues=(VenueCapital("aster", Decimal("400")), VenueCapital("lighter", Decimal("600"))),
    )
    assert snap.venue("lighter").venue == "lighter"  # found after skipping aster
    assert snap.venue("okx") is None  # not present
