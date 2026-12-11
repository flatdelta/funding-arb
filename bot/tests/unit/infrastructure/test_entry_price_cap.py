"""Per-venue IOC price cap resolution."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.application.settings import AppSettings
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.entry_price_cap import resolve_entry_price_caps
from bot.infrastructure.exchanges.profiles import all_profiles
from bot.tests.unit.application.test_settings import _kwargs


@dataclass(frozen=True)
class _P:
    half_spread_bps: Decimal


_PROFILES = {
    "binance": _P(Decimal("5")),
    "aster": _P(Decimal("20")),
    "lighter": _P(Decimal("25")),
}


def _settings(**overrides) -> AppSettings:
    return AppSettings(dry_run=True, **{**_kwargs(), "entry_price_cap_enabled": True, **overrides})


def test_disabled_resolves_to_none() -> None:
    assert resolve_entry_price_caps(_settings(entry_price_cap_enabled=False), _PROFILES) is None


def test_derived_cap_is_three_half_spreads_or_the_floor() -> None:
    caps = resolve_entry_price_caps(_settings(), _PROFILES)
    assert caps == {
        Exchange("binance"): Decimal("25"),  # 3 * 5 = 15 < floor 25
        Exchange("aster"): Decimal("60"),
        Exchange("lighter"): Decimal("75"),
    }


def test_override_wins_case_insensitively() -> None:
    caps = resolve_entry_price_caps(_settings(entry_price_cap_bps={"Aster": Decimal("40")}), _PROFILES)
    assert caps is not None
    assert caps[Exchange("aster")] == Decimal("40")
    assert caps[Exchange("binance")] == Decimal("25")


def test_floor_and_multiple_are_settings() -> None:
    caps = resolve_entry_price_caps(
        _settings(entry_price_cap_min_bps=Decimal("10"), entry_price_cap_half_spread_multiple=Decimal("2")),
        _PROFILES,
    )
    assert caps is not None
    assert caps[Exchange("binance")] == Decimal("10")
    assert caps[Exchange("aster")] == Decimal("40")


def test_every_registered_venue_gets_a_cap() -> None:
    caps = resolve_entry_price_caps(_settings(), all_profiles())
    assert caps is not None
    assert {e.name for e in caps} == set(all_profiles())
    assert all(bps >= Decimal("25") for bps in caps.values())
