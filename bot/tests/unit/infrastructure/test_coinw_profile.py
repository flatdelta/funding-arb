"""CoinW's profile - the first centralised venue with no ccxt class."""

from __future__ import annotations

from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.profiles import try_profile_for


def test_the_profile_hands_out_the_native_client() -> None:
    # Every ccxt-assuming seam gets this instead of a ccxt exchange.
    from bot.infrastructure.exchanges.coinw import CoinwPublicClient

    profile = try_profile_for(Exchange("coinw"))

    assert isinstance(profile.make_metadata_client(), CoinwPublicClient)


def test_symbols_translate_to_the_venues_form() -> None:
    profile = try_profile_for(Exchange("coinw"))

    assert profile.to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"
    # Anything already in another shape is left alone rather than mangled.
    assert profile.to_ccxt_symbol("BTC/USDT:USDT") == "BTC/USDT:USDT"


def test_quotes_are_routed_through_the_book() -> None:
    # The bulk ticker carries no bid/ask, so a ticker-based quote would be a
    # mid at best and a stale last at worst.
    profile = try_profile_for(Exchange("coinw"))

    assert profile.ticker_has_bbo is False


def test_it_is_not_offered_for_live_trading() -> None:
    profile = try_profile_for(Exchange("coinw"))

    assert profile.supports_live_ccxt is False


def test_it_counts_as_centralised() -> None:
    # The category follows the venue, not the transport: no ccxt class does not
    # make an exchange a DEX.
    from shared.venues import VENUES

    assert VENUES["coinw"].is_dex is False
    assert VENUES["coinw"].ccxt_class_id is None


def test_a_symbol_without_the_usdt_suffix_passes_through() -> None:
    profile = try_profile_for(Exchange("coinw"))

    assert profile.to_ccxt_symbol("BTCUSDC") == "BTCUSDC"
