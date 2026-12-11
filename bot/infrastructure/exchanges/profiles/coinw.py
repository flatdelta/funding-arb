"""CoinW profile - dry-run scan only."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class CoinwProfile(BaseExchangeBehaviour):
    name: str = "coinw"
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Published maker/taker on the instrument payload (commissionRate 0.0006).
    default_taker_fee: Decimal = Decimal("0.0006")
    default_maker_fee: Decimal = Decimal("0.0002")
    # No BBO in the bulk ticker -> quote from the book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("15")

    def make_metadata_client(self) -> object:
        from bot.infrastructure.exchanges.coinw import CoinwPublicClient

        return CoinwPublicClient()

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        """``BTCUSDT`` -> ``BTC/USDT:USDT``, and already-translated input left alone."""
        if "/" in bot_symbol:
            return bot_symbol
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDT:USDT"
        return bot_symbol
