"""Each supported venue ships one frozen dataclass implementing `ExchangeProfile` in this sub-package.
The registry below maps `Exchange` -> profile.
"""

from __future__ import annotations

from typing import cast

from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.ccxt_factory import UnsupportedExchangeError
from bot.infrastructure.exchanges.profile import ExchangeProfile
from bot.infrastructure.exchanges.profiles.apex import ApexProfile
from bot.infrastructure.exchanges.profiles.aster import AsterProfile
from bot.infrastructure.exchanges.profiles.backpack import BackpackProfile
from bot.infrastructure.exchanges.profiles.binance import BinanceProfile
from bot.infrastructure.exchanges.profiles.bingx import BingxProfile
from bot.infrastructure.exchanges.profiles.bitget import BitgetProfile
from bot.infrastructure.exchanges.profiles.bybit import BybitProfile
from bot.infrastructure.exchanges.profiles.coinw import CoinwProfile
from bot.infrastructure.exchanges.profiles.dydx import DydxProfile
from bot.infrastructure.exchanges.profiles.edgex import EdgexProfile
from bot.infrastructure.exchanges.profiles.extended import ExtendedProfile
from bot.infrastructure.exchanges.profiles.gate import GateProfile
from bot.infrastructure.exchanges.profiles.htx import HtxProfile
from bot.infrastructure.exchanges.profiles.hyperliquid import HyperliquidProfile
from bot.infrastructure.exchanges.profiles.kucoin import KucoinProfile
from bot.infrastructure.exchanges.profiles.lighter import LighterProfile
from bot.infrastructure.exchanges.profiles.mexc import MexcProfile
from bot.infrastructure.exchanges.profiles.okx import OkxProfile
from bot.infrastructure.exchanges.profiles.pacifica import PacificaProfile
from bot.infrastructure.exchanges.profiles.phemex import PhemexProfile


__all__ = [
    "ApexProfile",
    "AsterProfile",
    "BackpackProfile",
    "BinanceProfile",
    "BingxProfile",
    "BitgetProfile",
    "BybitProfile",
    "DydxProfile",
    "EdgexProfile",
    "ExtendedProfile",
    "GateProfile",
    "HtxProfile",
    "HyperliquidProfile",
    "KucoinProfile",
    "LighterProfile",
    "MexcProfile",
    "OkxProfile",
    "PacificaProfile",
    "PhemexProfile",
    "all_profiles",
    "profile_for",
    "try_profile_for",
]


# Cast each concrete to the Protocol - frozen dataclass instances structurally
# satisfy `ExchangeProfile`, but mypy refuses to infer that automatically
# because `Protocol` attribute matching against `@dataclass(frozen=True)`
# fields is conservative. The cast is type-only; it has no runtime cost.
_PROFILES: dict[str, ExchangeProfile] = {
    "apex": cast("ExchangeProfile", ApexProfile()),
    "aster": cast("ExchangeProfile", AsterProfile()),
    "backpack": cast("ExchangeProfile", BackpackProfile()),
    "binance": cast("ExchangeProfile", BinanceProfile()),
    "bingx": cast("ExchangeProfile", BingxProfile()),
    "bitget": cast("ExchangeProfile", BitgetProfile()),
    "bybit": cast("ExchangeProfile", BybitProfile()),
    "dydx": cast("ExchangeProfile", DydxProfile()),
    "edgex": cast("ExchangeProfile", EdgexProfile()),
    "coinw": cast("ExchangeProfile", CoinwProfile()),
    "extended": cast("ExchangeProfile", ExtendedProfile()),
    "gate": cast("ExchangeProfile", GateProfile()),
    "htx": cast("ExchangeProfile", HtxProfile()),
    "hyperliquid": cast("ExchangeProfile", HyperliquidProfile()),
    "kucoin": cast("ExchangeProfile", KucoinProfile()),
    "lighter": cast("ExchangeProfile", LighterProfile()),
    "mexc": cast("ExchangeProfile", MexcProfile()),
    "okx": cast("ExchangeProfile", OkxProfile()),
    "pacifica": cast("ExchangeProfile", PacificaProfile()),
    "phemex": cast("ExchangeProfile", PhemexProfile()),
}


def profile_for(exchange: Exchange) -> ExchangeProfile:
    """Return the profile for `exchange` or raise `UnsupportedExchangeError`."""
    p = _PROFILES.get(exchange.name)
    if p is None:
        raise UnsupportedExchangeError(f"no ExchangeProfile registered for {exchange.name!r}")
    return p


def try_profile_for(exchange: Exchange) -> ExchangeProfile | None:
    """Return the profile for `exchange`, or None if no profile is registered."""
    return _PROFILES.get(exchange.name)


def all_profiles() -> dict[str, ExchangeProfile]:
    """Return a fresh dict of `name -> profile` for every registered venue."""
    return dict(_PROFILES)
