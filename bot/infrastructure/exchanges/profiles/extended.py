"""Extended (x10 / StarkNet order-book perp DEX) profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class ExtendedProfile(BaseExchangeBehaviour):
    name: str = "extended"
    # Dry-run scan only - no live-trading client is constructed for extended.
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Extended taker/maker estimate; dry_run uses `dex_taker_fees` from config
    # for the scan, so this is only a fallback for the fee provider.
    default_taker_fee: Decimal = Decimal("0.0004")
    default_maker_fee: Decimal = Decimal("0.0001")
    # Extended exposes no ticker BBO -> quote via order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")  # thin DEX; mirrors Lighter calibration

    def make_metadata_client(self) -> object:
        # Extended has no ccxt class; hand the ccxt-assuming seams a native
        # REST adapter that quacks like a ccxt client for the reads they do.
        from bot.infrastructure.exchanges.extended import ExtendedPublicClient

        return ExtendedPublicClient()

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Extended perps settle in USDC: 'BTCUSDT' -> 'BTC/USDC:USDC'. The
        # data_daemon normalises Extended's 'BTC-USD' markets to the canonical
        # '...USDT' form; this reverses that for the quote/tradability path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse of to_ccxt_symbol: 'BTC/USDC:USDC' -> 'BTCUSDT'. The bot's
        # canonical symbol is always '{base}USDT' regardless of settle currency.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"
