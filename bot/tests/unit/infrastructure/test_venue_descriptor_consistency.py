"""Lock the shared ``VenueDescriptor`` facts to the live bot ``ExchangeProfile``."""

from __future__ import annotations

from bot.infrastructure.exchanges.profiles import all_profiles
from shared.venues import VENUES, try_descriptor_for


def test_every_bot_profile_has_a_descriptor() -> None:
    missing = sorted(set(all_profiles()) - set(VENUES))
    assert not missing, f"bot profiles without a VenueDescriptor: {missing}"


def test_every_descriptor_has_a_bot_profile() -> None:
    # Scope invariant: the descriptor registry is exactly the bot-profile set.
    extra = sorted(set(VENUES) - set(all_profiles()))
    assert not extra, f"descriptors with no bot profile (out of scope?): {extra}"


def test_descriptor_matches_profile_facts() -> None:
    for name, profile in all_profiles().items():
        desc = try_descriptor_for(name)
        assert desc is not None, name
        assert desc.ccxt_class_id == profile.ccxt_class_id, name
        assert desc.is_dex == profile.is_dex, name
        assert desc.fixed_funding_interval_hours == profile.fixed_funding_interval_hours, name
        assert desc.default_taker_fee == profile.default_taker_fee, name
        profile_usdc = profile.to_ccxt_symbol("BTCUSDT").endswith("USDC:USDC")
        assert desc.settles_in_usdc == profile_usdc, name
