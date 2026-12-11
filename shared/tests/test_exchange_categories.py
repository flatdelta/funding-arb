"""Sync check: the DEX set (now derived from shared.venues.VENUES.is_dex) must match the bot's profile
registry.
"""

from __future__ import annotations

from bot.infrastructure.exchanges.profiles import all_profiles
from shared.exchange_categories import DEX_VENUES


def test_dex_venues_matches_profile_registry() -> None:
    registry_dex = frozenset(name.lower() for name, profile in all_profiles().items() if profile.category == "dex")
    assert registry_dex == DEX_VENUES, (
        f"shared.exchange_categories.DEX_VENUES is out of sync with "
        f"bot.infrastructure.exchanges.profiles: "
        f"only-in-shared={DEX_VENUES - registry_dex}, "
        f"only-in-registry={registry_dex - DEX_VENUES}. "
        f"Add the venue to shared.venues.VENUES with is_dex=True to match the registry."
    )
