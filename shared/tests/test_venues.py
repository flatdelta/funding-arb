"""VenueDescriptor registry - isolated invariants (no bot/daemon imports)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from shared.venues import VENUES, descriptor_for, try_descriptor_for


def test_registry_key_matches_name() -> None:
    for key, desc in VENUES.items():
        assert key == desc.name


def test_quote_currency_follows_settlement() -> None:
    for desc in VENUES.values():
        expected = "USDC" if desc.settles_in_usdc else "USDT"
        assert desc.quote_currency == expected


def test_usdc_settled_venues_are_exactly_the_known_set() -> None:
    usdc = {d.name for d in VENUES.values() if d.settles_in_usdc}
    assert usdc == {"backpack", "dydx", "edgex", "extended", "hyperliquid", "lighter", "pacifica"}


def test_dex_venues_are_exactly_the_known_set() -> None:
    dex = {d.name for d in VENUES.values() if d.is_dex}
    assert dex == {"apex", "aster", "dydx", "edgex", "extended", "hyperliquid", "lighter", "pacifica"}


def test_descriptor_for_known_and_unknown() -> None:
    assert descriptor_for("binance").ccxt_class_id == "binanceusdm"
    assert try_descriptor_for("nope") is None
    with pytest.raises(KeyError):
        descriptor_for("nope")


def test_descriptor_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        descriptor_for("binance").name = "x"  # type: ignore[misc]
